# Sigma REST API wrapper with automatic 401 retry + token refresh.
#
# Sigma OAuth bearer tokens expire after ~1 hour. Long-running scripts (a
# 30-min conversion, an hour+ batch orchestration, an assessment readout)
# routinely outlive a single token and would otherwise fail mid-run.
#
# This module mirrors the shape of `tableau_rest.rb`. It provides:
#   - `Sigma.refresh_token!`         — invoke the browser-first dual-mode token
#                                       provider under a mutex
#   - `Sigma.auth_token`             — age-aware: re-mints automatically when
#                                       the token is older than TOKEN_TTL_SECONDS
#   - `Sigma.request(method, path)`  — catches 401, refreshes once, retries
#
# Token-freshness semantics (field lesson: sessions repeatedly hit 401s at
# ~+25min-past-expiry because `auth_token` kept returning the stale env token):
#   - A token minted by THIS process carries an in-memory minted_at stamp; when
#     it ages past TOKEN_TTL_SECONDS (50 min), auth_token re-mints proactively.
#   - The mint time is also surfaced as SIGMA_TOKEN_MINTED_AT (iso8601) so
#     child processes inherit the token's AGE along with the token itself.
#   - A token loaded from <WORK>/auth.json uses its mint metadata, with the
#     file's mtime retained as a backward-compatible fallback.
#   - A bare env SIGMA_API_TOKEN with no known age is honored as-is
#     (age-unknown) — the request helper's 401 handler re-mints ONCE and
#     retries, then fails loudly.
#
# Base URL: SIGMA_BASE_URL (explicit, always wins). A user whose only credential
# is a signed-in Sigma CLI profile may leave it unset; the token provider then
# reports the profile's host, which is validated like an explicit base URL.
# Optional env: SIGMA_API_TOKEN (initial token), browser-login keychain state,
# SIGMA_CLIENT_ID / SIGMA_CLIENT_SECRET fallback, and SIGMA_AUTH_MODE.
#
# Usage:
#   require_relative 'lib/sigma_rest'
#   wb = Sigma.request(:get, "/v2/workbooks/#{id}")
#   Sigma.request(:post, Sigma::CodeRep.create_path, body: Sigma::CodeRep.create_body(spec).to_json)
#
# All methods return parsed Hash/Array (or raw bytes for binary endpoints).

require 'net/http'
require 'uri'
require 'json'
require 'open3'
require 'time'

# Agent-neutral credential bootstrap. Claude Code injects creds from
# ~/.claude/settings.json into the env automatically; other agents (Cursor,
# Cortex Code, plain shell) don't. If the Sigma creds aren't in ENV yet, load
# them from the neutral cred file written by setup.rb. Existing env always wins.
_neutral_env = File.expand_path('~/.sigma-migration/env')
if ENV['SIGMA_CLIENT_ID'].nil? && File.exist?(_neutral_env)
  # An explicit SIGMA_CLI_PROFILE (set before this file is read) chooses the org
  # and its host, so the file's org-selecting keys must not leak in: org A's base
  # URL / client credentials would otherwise win and requests would go to org A.
  # "Explicit" = set by the caller, not copied from the file by an earlier loader
  # (that loader records the value it copied in SIGMA_CLI_PROFILE_FROM_FILE).
  _profile = ENV['SIGMA_CLI_PROFILE'].to_s.strip
  _auth_settings = %w[
    SIGMA_BASE_URL SIGMA_API_TOKEN SIGMA_AUTH_MODE SIGMA_CLIENT_ID
    SIGMA_CLIENT_SECRET SIGMA_CLI_PROFILE SIGMA_CONNECTION_ID SIGMA_TOKEN_MINTED_AT
    SIGMA_AUTH_METHOD
    SIGMA_FOLDER_ID SIGMA_WRITE_CONNECTION_ID
    TABLEAU_SERVER_URL TABLEAU_PAT_NAME TABLEAU_PAT_SECRET
    TABLEAU_SITE_CONTENT_URL TABLEAU_API_VERSION TABLEAU_AUTH_TOKEN TABLEAU_SITE_ID
  ].freeze
  _profile_pinned = !_profile.empty? && _profile != ENV['SIGMA_CLI_PROFILE_FROM_FILE'].to_s.strip
  _pinned_keys = %w[SIGMA_BASE_URL SIGMA_CLIENT_ID SIGMA_CLIENT_SECRET SIGMA_API_TOKEN SIGMA_AUTH_MODE].freeze
  File.foreach(_neutral_env, encoding: 'UTF-8') do |line|
    next unless (m = line.chomp.match(/\A\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)\z/))
    key, raw = m[1], m[2].strip
    next unless _auth_settings.include?(key)
    next if _profile_pinned && _pinned_keys.include?(key)
    raw = raw[1..-2] if raw.length >= 2 &&
      ((raw.start_with?("'") && raw.end_with?("'")) || (raw.start_with?('"') && raw.end_with?('"')))
    if key == 'SIGMA_CLI_PROFILE' && ENV[key].nil?
      # Tell a child token provider this profile came from the file, not the caller.
      ENV['SIGMA_CLI_PROFILE_FROM_FILE'] = raw
    end
    ENV[key] ||= raw
  end
end

# File-based token handoff (shell-neutral, kills the `eval "$(get-token.sh)"`
# bash idiom that PowerShell/cmd cannot run). scripts/get_token.py writes
# <WORK>/auth.json = {"SIGMA_API_TOKEN": ..., "SIGMA_BASE_URL": ...}. Read it
# here so any shell/agent can mint once (python) and every downstream Ruby
# script picks the token up. Precedence: explicit env ALWAYS wins → auth.json →
# (later) dual-mode provider refresh. auth.json is
# .gitignored and holds a live bearer token — never print it.
if ENV['SIGMA_API_TOKEN'].nil?
  _auth_candidates = [ENV['SIGMA_WORKDIR'], Dir.pwd].compact
                        .map { |d| File.join(d, 'auth.json') }
  _auth_path = _auth_candidates.find { |p| File.exist?(p) }
  if _auth_path
    begin
      _auth = JSON.parse(File.read(_auth_path, encoding: 'bom|utf-8'))
      if _auth['SIGMA_API_TOKEN']
        ENV['SIGMA_API_TOKEN'] ||= _auth['SIGMA_API_TOKEN']
        # Current providers include mint metadata. Older auth.json files do
        # not, so retain the file-mtime fallback for backward compatibility.
        _minted_at = _auth['SIGMA_TOKEN_MINTED_AT']
        _minted_at ||= File.mtime(_auth_path).utc.iso8601 unless _auth['SIGMA_AUTH_METHOD'] == 'sigma-cli'
        ENV['SIGMA_TOKEN_MINTED_AT'] ||= _minted_at if _minted_at
      end
      ENV['SIGMA_BASE_URL'] ||= _auth['SIGMA_BASE_URL'] if _auth['SIGMA_BASE_URL']
      ENV['SIGMA_AUTH_METHOD'] ||= _auth['SIGMA_AUTH_METHOD'] if _auth['SIGMA_AUTH_METHOD']
    rescue JSON::ParserError
      # A corrupt auth.json must not wedge the run — fall through to self-mint.
    end
  end
end

module Sigma
  class Error < StandardError; end
  class AuthError < Error; end

  # Sigma bearer tokens live ~60 minutes. Any token older than this is treated
  # as stale and re-minted proactively (50 min leaves a safety margin), so long
  # phases stop tripping over mid-run 401s from a token that quietly expired.
  TOKEN_TTL_SECONDS = 50 * 60

  @token_mutex = Mutex.new
  @base_mutex = Mutex.new
  @token_override = nil
  @minted_at = nil
  @refresh_inflight = false

  module_function

  # SIGMA_BASE_URL, or - for a user whose only credential is a signed-in Sigma
  # CLI profile - the host the token provider reports for that profile. An
  # explicit SIGMA_BASE_URL (env, ~/.sigma-migration/env, auth.json) always
  # wins. A caller-supplied SIGMA_API_TOKEN with no base URL never triggers
  # derivation: that token's host is unknown, and silently swapping it for the
  # CLI's token could change identity.
  # Validate a base URL once per (base, insecure-override) pair so the
  # insecure-override WARNING prints once, not on every call. Only a base that
  # passed validation is cached (a raise leaves the cache untouched), and the
  # key includes the override flag so flipping it re-validates.
  def validate_once(base)
    (@validated_bases ||= {})[[base, ENV['SIGMA_ALLOW_INSECURE_BASE_URL'] == '1']] ||= (Sigma.validate_base_url!(base); true)
  end

  def base_url
    value = ENV['SIGMA_BASE_URL']
    unless value.nil? || value.empty?
      validate_once(value)
      return value
    end
    @base_mutex.synchronize do
      value = ENV['SIGMA_BASE_URL']
      unless value.nil? || value.empty?
        validate_once(value)
        return value
      end
      raise Error, 'SIGMA_BASE_URL not set' unless ENV['SIGMA_API_TOKEN'].to_s.empty?
      refresh_token! # stores the provider-reported base URL, validated
      value = ENV['SIGMA_BASE_URL']
      if value.nil? || value.empty?
        raise Error, 'SIGMA_BASE_URL not set (the token provider did not report one; ' \
                     'set it, or sign in with the Sigma CLI: sigma auth login)'
      end
      value
    end
  end

  # Security (A2): only transmit Sigma credentials to an https://
  # sigmacomputing.com host. A poisoned SIGMA_BASE_URL would otherwise
  # exfiltrate the client id/secret. Opt out (self-hosted/dev) with
  # SIGMA_ALLOW_INSECURE_BASE_URL=1 (loud warning).
  def self.validate_base_url!(base)
    if ENV['SIGMA_ALLOW_INSECURE_BASE_URL'] == '1'
      warn "WARNING: SIGMA_ALLOW_INSECURE_BASE_URL=1 — skipping SIGMA_BASE_URL validation (#{base})"; return
    end
    u = (URI.parse(base) rescue nil); host = u&.host&.downcase
    abort 'FATAL: refusing ambiguous SIGMA_BASE_URL authority' if u&.userinfo || base.to_s.include?('\\')
    abort "FATAL: SIGMA_BASE_URL must use https:// (got '#{base}') — refusing to send Sigma credentials." unless u&.scheme == 'https'
    abort "FATAL: SIGMA_BASE_URL host '#{host}' is not a sigmacomputing.com host — refusing to send Sigma credentials. Set SIGMA_ALLOW_INSECURE_BASE_URL=1 to override." unless host == 'sigmacomputing.com' || host&.end_with?('.sigmacomputing.com')
  end

  # Return a token that is safe to use RIGHT NOW.
  #   - No token anywhere → mint one.
  #   - Known mint time (this process minted it, a parent surfaced
  #     SIGMA_TOKEN_MINTED_AT, or auth.json's mtime) and age > TTL → re-mint
  #     through the dual-mode provider.
  #   - Age unknown (bare env SIGMA_API_TOKEN) → honored as-is; the request
  #     helper's 401 handler re-mints once and retries.
  def auth_token
    tok = @token_mutex.synchronize { @token_override } || ENV['SIGMA_API_TOKEN']
    return refresh_token! if tok.nil? || tok.empty?
    return refresh_token! if token_stale?
    tok
  end

  # When the current token was minted, if known. The in-memory stamp (set by
  # refresh_token! in this process) wins; else SIGMA_TOKEN_MINTED_AT (iso8601,
  # set by a parent process's mint or by the auth.json bootstrap from mtime).
  # nil = age unknown.
  def token_minted_at
    return nil if ENV['SIGMA_AUTH_METHOD'] == 'sigma-cli'
    m = @token_mutex.synchronize { @minted_at }
    return m if m
    ts = ENV['SIGMA_TOKEN_MINTED_AT'].to_s
    return nil if ts.empty?
    begin
      Time.parse(ts)
    rescue ArgumentError
      nil
    end
  end

  def token_stale?
    minted = token_minted_at
    !minted.nil? && (Time.now - minted) > TOKEN_TTL_SECONDS
  end

  # Invoke sigma-api's canonical multi-source provider. In auto mode it checks the
  # browser keychain first, then the Sigma CLI, then client credentials, and verifies
  # the result with redirect-disabled /v2/whoami. All provider output is parsed
  # as data; no shell output is eval'd.
  def token_provider_result
    provider_paths = [
      ENV['SIGMA_TOKEN_PROVIDER'],
      File.expand_path('../get_token.py', __dir__),
      File.expand_path('../vendor/get_token.py', __dir__),
      File.expand_path('../scripts/get_token.py', __dir__),
      File.expand_path('../../../sigma-api/scripts/get_token.py', __dir__)
    ].compact
    provider = provider_paths.find { |path| File.file?(path) }
    raise AuthError, 'Sigma get_token.py provider not found' unless provider

    python_commands = []
    python_commands << [ENV['SIGMA_PYTHON']] unless ENV['SIGMA_PYTHON'].to_s.empty?
    python_commands.concat([['python3'], ['python'], ['py', '-3']])
    output = error = status = nil
    provider_args = [provider, '--print-export']
    provider_args.concat(['--auth-mode', 'sigma-cli']) if ENV['SIGMA_AUTH_METHOD'] == 'sigma-cli'
    python_commands.each do |command|
      begin
        output, error, status = Open3.capture3(*command, *provider_args)
      rescue Errno::ENOENT
        next
      end
      break
    end

    if status.nil?
      shell_paths = [
        File.expand_path('../get-token.sh', __dir__),
        File.expand_path('../vendor/get-token.sh', __dir__),
        File.expand_path('../scripts/get-token.sh', __dir__),
        File.expand_path('../../../sigma-api/scripts/get-token.sh', __dir__)
      ]
      shell = shell_paths.find { |path| File.file?(path) }
      raise AuthError, 'Python and Sigma get-token.sh are unavailable' unless shell
      begin
        output, error, status = Open3.capture3('bash', shell)
      rescue Errno::ENOENT
        raise AuthError, 'Python and bash are unavailable; cannot refresh the Sigma token'
      end
    end

    unless status.success?
      detail = error.to_s.strip
      raise AuthError, "Sigma token provider failed#{detail.empty? ? '' : ": #{detail}"}"
    end

    values = {}
    output.each_line do |line|
      match = line.chomp.match(/\Aexport (SIGMA_API_TOKEN|SIGMA_TOKEN_MINTED_AT|SIGMA_AUTH_METHOD|SIGMA_BASE_URL)=([A-Za-z0-9._~+\/=:-]+)\z/)
      values[match[1]] = match[2] if match
    end
    required = %w[SIGMA_API_TOKEN SIGMA_AUTH_METHOD]
    # Every method except the Sigma CLI (whose tokens have no known age) must
    # report when the token was minted.
    required << 'SIGMA_TOKEN_MINTED_AT' unless values['SIGMA_AUTH_METHOD'] == 'sigma-cli'
    missing = required.reject { |key| values[key] && !values[key].empty? }
    raise AuthError, "Sigma token provider omitted #{missing.join(', ')}" unless missing.empty?

    values
  end

  # Store a fresh dual-mode provider result.
  # Thread-safe and single-flight: concurrent callers all wait for one
  # provider invocation and share the result. Returns the new token.
  def refresh_token!
    flight = nil
    owner = false
    begin
      @token_mutex.synchronize do
        if @refresh_inflight
          flight = @refresh_flight
          raise AuthError, 'recursive token refresh' if flight[:owner] == Thread.current
          flight[:condition].wait(@token_mutex) until flight[:done]
          raise flight[:error] if flight[:error]
          return flight[:token]
        end
        flight = { owner: Thread.current, condition: ConditionVariable.new, done: false }
        owner = true
        @refresh_flight = flight
        @refresh_inflight = true
      end
      values = token_provider_result
      tok = values.fetch('SIGMA_API_TOKEN')
      minted_value = values['SIGMA_TOKEN_MINTED_AT']
      if (minted_value.nil? || minted_value.empty?) && values['SIGMA_AUTH_METHOD'] != 'sigma-cli'
        raise AuthError, 'Sigma token provider omitted SIGMA_TOKEN_MINTED_AT'
      end
      begin
        minted_at = Time.parse(minted_value) if minted_value && !minted_value.empty?
      rescue ArgumentError
        raise AuthError, 'Sigma token provider returned an invalid mint timestamp'
      end
      # A base URL the provider derived (Sigma CLI profile) is validated with the
      # same host check as an explicit one, BEFORE anything is stored or any
      # request is made. An explicit SIGMA_BASE_URL is never overwritten.
      derived = values['SIGMA_BASE_URL']
      if derived && ENV['SIGMA_BASE_URL'].to_s.empty?
        Sigma.validate_base_url!(derived)
        ENV['SIGMA_BASE_URL'] = derived
      end
      @token_mutex.synchronize do
        @token_override = tok
        @minted_at = minted_at
        ENV.delete('SIGMA_TOKEN_MINTED_AT') unless minted_at
        values.each { |key, value| ENV[key] = value unless key == 'SIGMA_BASE_URL' }
        flight[:token] = tok
      end
      tok
    rescue Exception => error # Wake waiters even when provider host validation exits; never swallow it.
      flight[:error] = error if owner
      raise
    ensure
      if owner
        @token_mutex.synchronize do
          flight[:error] ||= AuthError.new('token refresh aborted') unless flight.key?(:token)
          flight[:done] = true
          @refresh_inflight = false
          flight[:condition].broadcast
        end
      end
    end
  end

  # Exhaustively read a paginated LIST endpoint: GET `path` with limit=1000
  # (the documented API maximum; the server default is 50) and follow
  # `nextPage` tokens until exhausted, returning the concatenated `entries`.
  # Unpaginated single-page responses reached END OF SUPPORT on 2026-06-02 —
  # a bare first-page GET now silently truncates at the default page size
  # (field case: a 599-column workbook whose error-column audit saw only the
  # first page). `path` may already carry a query string. The nextPage token
  # is opaque (URL-encoded on reuse); a repeated token or a non-Hash body ends
  # the loop defensively rather than spinning — and the repeated-token stop
  # names itself on stderr, because a silent defensive stop is invisible
  # truncation, the exact bug class this helper exists to remove.
  #
  # An optional block receives each page's parsed body as it arrives; callers
  # use it for page-level observability (e.g. announcing a multi-page fetch on
  # stderr) without re-implementing the loop.
  # Sigma's list endpoints use TWO different pagination conventions, and the
  # cursor field name and the query-param name must be matched as a PAIR:
  #   `nextPage`      -> send back as `page=`        (most /v2 list endpoints)
  #   `nextPageToken` -> send back as `pageToken=`   (e.g. the columns endpoint,
  #                                                   /v2/connections/tables/{inodeId}/columns)
  # Handling only the first convention is a SILENT TRUNCATION, not an error: the
  # second-convention endpoints simply never expose `nextPage`, so the loop ends
  # after page 1 and returns exactly the server's default page size (50) with no
  # warning. Measured live on a real 149-column table: 50 of 149 columns
  # returned, which surfaced downstream as 99 phantom "missing" columns in the
  # domo column pre-flight — and, far worse, would let assert-phase6-ran.rb's
  # error-column audit inspect only the first 50 columns of a wide table and
  # still report clean (bead 0h11; same class as bf1f, different endpoint).
  # Mixing the pair is its own trap: feeding a `nextPageToken` back as `page=`
  # makes the server re-serve page 1 forever, so the repeated-cursor guard below
  # is what keeps a half-fix from becoming an infinite loop.
  def list_entries(path, limit: 1000, http: nil)
    entries = []
    cursor = nil
    cursor_param = nil
    seen = {}
    pages = 0
    loop do
      qs = "limit=#{limit.to_i}"
      qs += "&#{cursor_param}=#{URI.encode_www_form_component(cursor)}" if cursor
      data = request(:get, "#{path}#{path.include?('?') ? '&' : '?'}#{qs}", http: http)
      break unless data.is_a?(Hash)
      pages += 1
      yield data if block_given?
      entries.concat(data['entries'] || [])

      # Read whichever cursor this endpoint actually returned, and remember the
      # param it must be sent back as.
      if !data['nextPage'].nil? && !data['nextPage'].to_s.empty?
        cursor = data['nextPage']
        cursor_param = 'page'
      elsif !data['nextPageToken'].nil? && !data['nextPageToken'].to_s.empty?
        cursor = data['nextPageToken']
        cursor_param = 'pageToken'
      else
        break
      end

      if seen[cursor]
        warn "#{path}: server repeated #{cursor_param} cursor #{cursor.inspect} — " \
             "stopping after #{pages} page(s) to avoid an infinite loop (list may be incomplete)"
        break
      end
      seen[cursor] = true
    end
    entries
  end

  def request(method, path, body: nil, content_type: 'application/json', accept: 'application/json', binary: false, http: nil)
    # A2 on the request path too: a pre-minted SIGMA_API_TOKEN skips the token
    # exchange, so the bearer token must not reach an unvalidated host.
    base = base_url
    validate_once(base)
    uri = URI("#{base}#{path}")
    attempts = 0
    loop do
      attempts += 1
      req = case method
            when :get    then Net::HTTP::Get.new(uri)
            when :post   then Net::HTTP::Post.new(uri)
            when :put    then Net::HTTP::Put.new(uri)
            when :patch  then Net::HTTP::Patch.new(uri)
            when :delete then Net::HTTP::Delete.new(uri)
            else raise ArgumentError, "unsupported method #{method}"
            end
      req['Authorization'] = "Bearer #{auth_token}"
      req['Accept']        = accept
      if body
        req['Content-Type'] = content_type
        req.body = body
      end

      res = if http
              http.request(req)
            else
              Net::HTTP.start(uri.host, uri.port, use_ssl: true, read_timeout: 120) { |h| h.request(req) }
            end

      # Sigma returns 401 with code:"unauthorized" when the bearer expires.
      # Refresh once and retry; on a second 401, surface the error.
      if res.code.to_i == 401 && attempts == 1
        refresh_token!
        next
      end
      unless res.is_a?(Net::HTTPSuccess)
        raise Error, "#{method.upcase} #{path} -> #{res.code} #{res.message}\n#{res.body}"
      end
      return res.body if binary
      return res.body unless accept == 'application/json'
      return res.body.empty? ? nil : JSON.parse(res.body)
    end
  end
end
