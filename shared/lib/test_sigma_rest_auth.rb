#!/usr/bin/env ruby
# frozen_string_literal: true

require 'minitest/autorun'
require 'net/http'
require 'timeout'
require_relative 'sigma_rest'

class SigmaRestDualAuthTest < Minitest::Test
  BASE = 'https://api.sigmacomputing.com'
  PROVIDER = {
    'SIGMA_API_TOKEN' => 'browser-refreshed-token',
    'SIGMA_TOKEN_MINTED_AT' => '2026-10-05T20:00:00Z',
    'SIGMA_AUTH_METHOD' => 'browser'
  }.freeze

  class SequenceHTTP
    attr_reader :authorization

    def initialize(*responses)
      @responses = responses
      @authorization = []
    end

    def request(request)
      @authorization << request['Authorization']
      @responses.shift
    end
  end

  def response(klass, code, message, body)
    value = klass.new('1.1', code, message)
    value.instance_variable_set(:@read, true)
    value.instance_variable_set(:@body, body)
    value
  end

  def setup
    @saved = ENV.to_h
    ENV['SIGMA_BASE_URL'] = BASE
    ENV['SIGMA_API_TOKEN'] = 'caller-token'
    %w[SIGMA_CLIENT_ID SIGMA_CLIENT_SECRET SIGMA_TOKEN_MINTED_AT SIGMA_AUTH_METHOD].each do |key|
      ENV.delete(key)
    end
    Sigma.instance_variable_set(:@token_override, nil)
    Sigma.instance_variable_set(:@minted_at, nil)
    Sigma.instance_variable_set(:@refresh_inflight, false)
  end

  def teardown
    ENV.replace(@saved)
  end

  def test_unknown_age_caller_token_waits_for_401_then_refreshes_without_client_id
    http = SequenceHTTP.new(
      response(Net::HTTPUnauthorized, '401', 'Unauthorized', '{"code":"unauthorized"}'),
      response(Net::HTTPOK, '200', 'OK', '{"ok":true}')
    )

    result = Sigma.stub(:token_provider_result, PROVIDER) do
      Sigma.request(:get, '/v2/whoami', http: http)
    end

    assert_equal({ 'ok' => true }, result)
    assert_equal ['Bearer caller-token', 'Bearer browser-refreshed-token'], http.authorization
    assert_equal 'browser', ENV['SIGMA_AUTH_METHOD']
  end

  def test_known_stale_token_refreshes_proactively_without_client_id
    ENV['SIGMA_TOKEN_MINTED_AT'] = '2026-10-05T19:09:59Z'

    token = Time.stub(:now, Time.utc(2026, 10, 5, 20, 0, 0)) do
      Sigma.stub(:token_provider_result, PROVIDER) { Sigma.auth_token }
    end

    assert_equal 'browser-refreshed-token', token
  end

  def test_cli_token_never_refreshes_proactively
    ENV['SIGMA_AUTH_METHOD'] = 'sigma-cli'
    ENV['SIGMA_TOKEN_MINTED_AT'] = '2000-01-01T00:00:00Z'
    token = Sigma.stub(:token_provider_result, -> { flunk 'provider should not run' }) { Sigma.auth_token }
    assert_equal 'caller-token', token
  end

  def test_cli_401_remint_pins_provider_to_cli_mode
    ENV['SIGMA_AUTH_METHOD'] = 'sigma-cli'
    captured = nil
    status = Object.new
    status.define_singleton_method(:success?) { true }
    runner = lambda do |*args|
      captured = args
      ["export SIGMA_API_TOKEN=cli-refreshed-token\nexport SIGMA_AUTH_METHOD=sigma-cli\n", '', status]
    end
    values = Open3.stub(:capture3, runner) { Sigma.token_provider_result }

    assert_equal 'cli-refreshed-token', values['SIGMA_API_TOKEN']
    assert_includes captured.each_cons(2).to_a, ['--auth-mode', 'sigma-cli']
  end

  def provider_run(stdout)
    status = Object.new
    status.define_singleton_method(:success?) { true }
    Open3.stub(:capture3, ->(*_args) { [stdout, '', status] }) { Sigma.token_provider_result }
  end

  def test_provider_output_without_mint_time_is_rejected_for_non_cli_methods
    %w[browser client-credentials].each do |method|
      err = assert_raises(Sigma::AuthError) do
        provider_run("export SIGMA_API_TOKEN=minted-token\nexport SIGMA_AUTH_METHOD=#{method}\n")
      end
      assert_match(/SIGMA_TOKEN_MINTED_AT/, err.message)
    end
  end

  def test_provider_output_without_mint_time_is_accepted_for_sigma_cli
    values = provider_run("export SIGMA_API_TOKEN=cli-token\nunset SIGMA_TOKEN_MINTED_AT\nexport SIGMA_AUTH_METHOD=sigma-cli\n")
    assert_equal 'cli-token', values['SIGMA_API_TOKEN']
    refute values.key?('SIGMA_TOKEN_MINTED_AT')
  end

  def test_refresh_requires_mint_time_unless_sigma_cli
    [{ 'SIGMA_API_TOKEN' => 'token' },
     { 'SIGMA_API_TOKEN' => 'token', 'SIGMA_AUTH_METHOD' => 'browser' }].each do |incomplete|
      assert_raises(Sigma::AuthError) do
        Sigma.stub(:token_provider_result, incomplete) { Sigma.refresh_token! }
      end
    end
    cli = { 'SIGMA_API_TOKEN' => 'cli-token', 'SIGMA_AUTH_METHOD' => 'sigma-cli' }
    ENV['SIGMA_TOKEN_MINTED_AT'] = '2000-01-01T00:00:00Z'
    assert_equal 'cli-token', Sigma.stub(:token_provider_result, cli) { Sigma.refresh_token! }
    assert_nil ENV['SIGMA_TOKEN_MINTED_AT']
    assert_nil Sigma.token_minted_at
  end

  def test_second_401_is_not_retried
    http = SequenceHTTP.new(
      response(Net::HTTPUnauthorized, '401', 'Unauthorized', '{}'),
      response(Net::HTTPUnauthorized, '401', 'Unauthorized', '{}')
    )

    assert_raises(Sigma::Error) do
      Sigma.stub(:token_provider_result, PROVIDER) do
        Sigma.request(:get, '/v2/whoami', http: http)
      end
    end
    assert_equal 2, http.authorization.length
  end

  def test_killed_refresh_releases_waiter_with_auth_error_and_allows_retry
    entered, release = Queue.new, Queue.new
    threads = []
    Sigma.stub(:token_provider_result, -> { entered << true; release.pop; PROVIDER }) do
      begin
        owner = Thread.new { Sigma.refresh_token! }
        threads << owner
        Timeout.timeout(3) { entered.pop }
        waiter = Thread.new { Sigma.refresh_token! rescue $! }
        threads << waiter
        Timeout.timeout(3) { Thread.pass until waiter.status != 'run' }
        owner.kill
        owner.join
        error = Timeout.timeout(3) { waiter.value }
        assert_kind_of Sigma::AuthError, error
        assert_match(/aborted/, error.message)
      ensure
        release << true
        threads.each { |thread| thread.kill if thread.alive? }
        threads.each(&:join)
      end
    end
    assert_equal 'browser-refreshed-token', Sigma.stub(:token_provider_result, PROVIDER) { Sigma.refresh_token! }
  end

  def test_recursive_refresh_and_invalid_mint_time_fail_as_auth_errors
    assert_raises(Sigma::AuthError) do
      Sigma.stub(:token_provider_result, -> { Sigma.refresh_token! }) { Sigma.refresh_token! }
    end
    assert_raises(Sigma::AuthError) do
      Sigma.stub(:token_provider_result, PROVIDER.merge('SIGMA_TOKEN_MINTED_AT' => 'invalid')) { Sigma.refresh_token! }
    end
    assert_equal 'browser-refreshed-token', Sigma.stub(:token_provider_result, PROVIDER) { Sigma.refresh_token! }
  end

  def test_concurrent_refresh_waits_for_one_successful_mint
    Sigma.instance_variable_set(:@token_override, 'expired-token')
    entered, release = Queue.new, Queue.new
    calls = 0
    provider = lambda { calls += 1; entered << true; release.pop; PROVIDER }
    threads = []
    Sigma.stub(:token_provider_result, provider) do
      begin
        threads << Thread.new { Sigma.refresh_token! }
        Timeout.timeout(3) { entered.pop }
        waiters = 3.times.map { Thread.new { Sigma.refresh_token! } }
        threads.concat(waiters)
        Timeout.timeout(3) { Thread.pass until waiters.all? { |thread| thread.status != 'run' } }
        release << true
        values = Timeout.timeout(3) { threads.map(&:value) }
        assert_equal ['browser-refreshed-token'] * 4, values
        assert_equal 1, calls
      ensure
        release << true
        threads.each { |thread| thread.kill if thread.alive? }
        threads.each(&:join)
      end
    end
  end

  def test_concurrent_refresh_shares_failure_and_allows_later_retry
    Sigma.instance_variable_set(:@token_override, 'expired-token')
    entered, release = Queue.new, Queue.new
    calls = 0
    provider = lambda { calls += 1; entered << true; release.pop; raise Sigma::AuthError, 'synthetic mint failure' }
    attempt = -> { Sigma.refresh_token! rescue $! }
    threads = []
    Sigma.stub(:token_provider_result, provider) do
      begin
        threads << Thread.new(&attempt)
        Timeout.timeout(3) { entered.pop }
        waiters = 3.times.map { Thread.new(&attempt) }
        threads.concat(waiters)
        Timeout.timeout(3) { Thread.pass until waiters.all? { |thread| thread.status != 'run' } }
        release << true
        errors = Timeout.timeout(3) { threads.map(&:value) }
        assert errors.all? { |error| error.is_a?(Sigma::AuthError) }, errors.inspect
        assert_equal 1, calls
      ensure
        release << true
        threads.each { |thread| thread.kill if thread.alive? }
        threads.each(&:join)
      end
    end
    assert_equal 'browser-refreshed-token', Sigma.stub(:token_provider_result, PROVIDER) { Sigma.refresh_token! }
  end
end

# CLI-only user: SIGMA_BASE_URL unset, the provider supplies the host.
class SigmaRestDerivedBaseTest < Minitest::Test
  require 'tmpdir'
  require 'rbconfig'

  CLI_BASE = 'https://aws-api.sigmacomputing.com'
  # Built at runtime (header {"alg":"none"}, payload {"sub":"test"}, signature
  # "signature") so no JWT-shaped literal sits in the source.
  FAKE_JWT = ['{"alg":"none"}', '{"sub":"test"}', 'signature']
             .map { |part| [part].pack('m0').tr('+/', '-_').delete('=') }.join('.')
  PROVIDER = {
    'SIGMA_API_TOKEN' => FAKE_JWT,
    'SIGMA_AUTH_METHOD' => 'sigma-cli',
    'SIGMA_BASE_URL' => CLI_BASE
  }.freeze
  FAKE_SIGMA = <<~'SH'
    #!/bin/bash
    # Synthetic stand-in for the Sigma CLI.
    if [ "$1 $2" = "auth --help" ]; then echo "Commands: login token status"; exit 0; fi
    if [ "$1 $2" = "auth status" ]; then
      { echo "Profile:   example-profile"; echo "${FAKE_SIGMA_BASE_LABEL:-Base URL}:  ${FAKE_SIGMA_BASE}"; echo "Auth:      OK (token acquired)"; } >&2
      exit 0
    fi
    if [ "$1 $2" = "auth token" ]; then printf '%s\n' "${FAKE_SIGMA_TOKEN}"; exit 0; fi
    exit 3
  SH

  class RecordingHTTP
    attr_reader :urls, :authorization

    def initialize
      @urls = []
      @authorization = []
    end

    def request(request)
      @urls << request.uri.to_s
      @authorization << request['Authorization']
      value = Net::HTTPOK.new('1.1', '200', 'OK')
      value.instance_variable_set(:@read, true)
      value.instance_variable_set(:@body, '{"ok":true}')
      value
    end
  end

  def setup
    @saved = ENV.to_h
    %w[SIGMA_BASE_URL SIGMA_API_TOKEN SIGMA_CLIENT_ID SIGMA_CLIENT_SECRET SIGMA_TOKEN_MINTED_AT
       SIGMA_AUTH_METHOD SIGMA_AUTH_MODE SIGMA_TOKEN_PROVIDER SIGMA_PYTHON].each { |key| ENV.delete(key) }
    Sigma.instance_variable_set(:@token_override, nil)
    Sigma.instance_variable_set(:@minted_at, nil)
    Sigma.instance_variable_set(:@refresh_inflight, false)
    Sigma.instance_variable_set(:@validated_bases, nil)
  end

  def teardown
    ENV.replace(@saved)
  end

  def test_request_derives_base_url_from_the_provider_result
    http = RecordingHTTP.new
    Sigma.stub(:token_provider_result, PROVIDER) do
      assert_equal({ 'ok' => true }, Sigma.request(:get, '/v2/whoami', http: http))
    end
    assert_equal ["#{CLI_BASE}/v2/whoami"], http.urls
    assert_equal ["Bearer #{FAKE_JWT}"], http.authorization
    assert_equal CLI_BASE, ENV['SIGMA_BASE_URL']
    assert_equal 'sigma-cli', ENV['SIGMA_AUTH_METHOD']
    assert_nil Sigma.token_minted_at
  end

  def test_derived_non_sigma_host_is_refused_before_any_request
    http = RecordingHTTP.new
    evil = PROVIDER.merge('SIGMA_BASE_URL' => 'https://api.evil.test')
    err = assert_raises(SystemExit) do
      capture_io do
        Sigma.stub(:token_provider_result, evil) { Sigma.request(:get, '/v2/whoami', http: http) }
      end
    end
    refute err.success?
    assert_empty http.urls
    assert_nil ENV['SIGMA_BASE_URL']
    assert_nil ENV['SIGMA_API_TOKEN']
  end

  def test_derived_non_https_host_is_refused
    http = RecordingHTTP.new
    plain = PROVIDER.merge('SIGMA_BASE_URL' => 'http://aws-api.sigmacomputing.com')
    assert_raises(SystemExit) do
      capture_io do
        Sigma.stub(:token_provider_result, plain) { Sigma.request(:get, '/v2/whoami', http: http) }
      end
    end
    assert_empty http.urls
  end

  def test_explicit_base_url_wins_over_a_derived_one
    ENV['SIGMA_BASE_URL'] = 'https://api.sigmacomputing.com'
    ENV['SIGMA_API_TOKEN'] = FAKE_JWT
    http = RecordingHTTP.new
    Sigma.stub(:token_provider_result, PROVIDER) { Sigma.request(:get, '/v2/whoami', http: http) }
    assert_equal ['https://api.sigmacomputing.com/v2/whoami'], http.urls
    # A refresh (as after a 401) must not rewrite an explicit base URL either.
    Sigma.stub(:token_provider_result, PROVIDER) { Sigma.refresh_token! }
    assert_equal 'https://api.sigmacomputing.com', ENV['SIGMA_BASE_URL']
  end

  def test_a_caller_token_without_a_base_url_never_triggers_derivation
    ENV['SIGMA_API_TOKEN'] = 'caller-token'
    called = false
    Sigma.stub(:token_provider_result, -> { called = true; PROVIDER }) do
      assert_raises(Sigma::Error) { Sigma.request(:get, '/v2/whoami', http: RecordingHTTP.new) }
    end
    refute called
  end

  def test_provider_without_a_base_url_leaves_the_clear_error
    no_base = PROVIDER.reject { |key, _| key == 'SIGMA_BASE_URL' }
    err = assert_raises(Sigma::Error) do
      Sigma.stub(:token_provider_result, no_base) { Sigma.request(:get, '/v2/whoami', http: RecordingHTTP.new) }
    end
    assert_match(/SIGMA_BASE_URL/, err.message)
  end

  def test_fake_cli_through_the_real_provider_reaches_the_derived_host
    provider = ['../get_token.py', '../scripts/get_token.py']
               .map { |rel| File.expand_path(rel, __dir__) }.find { |path| File.file?(path) }
    skip 'get_token.py is not vendored next to this sigma_rest.rb' unless provider
    Dir.mktmpdir do |tmp|
      bindir = File.join(tmp, 'bin')
      Dir.mkdir(bindir)
      File.write(File.join(bindir, 'sigma'), FAKE_SIGMA)
      File.chmod(0o700, File.join(bindir, 'sigma'))
      # The real provider, minus its network /v2/whoami verification.
      wrapper = File.join(tmp, 'provider.py')
      File.write(wrapper, <<~PY)
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location('gt', #{provider.inspect})
        gt = importlib.util.module_from_spec(spec); spec.loader.exec_module(gt)
        gt._verify_token = lambda r: r
        sys.exit(gt.main(sys.argv[1:]))
      PY
      ENV['HOME'] = tmp
      ENV['PATH'] = "#{bindir}#{File::PATH_SEPARATOR}#{ENV['PATH']}"
      ENV['SIGMA_TOKEN_PROVIDER'] = wrapper
      ENV['FAKE_SIGMA_BASE'] = CLI_BASE
      ENV['FAKE_SIGMA_TOKEN'] = FAKE_JWT
      ENV['SIGMA_AUTH_MODE'] = 'sigma-cli'
      http = RecordingHTTP.new
      Sigma.request(:get, '/v2/whoami', http: http)
      assert_equal ["#{CLI_BASE}/v2/whoami"], http.urls
      assert_equal ["Bearer #{FAKE_JWT}"], http.authorization
      assert_equal 'sigma-cli', ENV['SIGMA_AUTH_METHOD']
    end
  end
end

# An explicit SIGMA_CLI_PROFILE pins the org: the settings file's base URL and
# client credentials (another org's) must not be loaded. The loader runs at
# require time, so each case runs in a fresh Ruby process with a temp HOME.
class SigmaRestExplicitProfileTest < Minitest::Test
  require 'tmpdir'
  require 'open3'
  require 'rbconfig'

  CLI_BASE = SigmaRestDerivedBaseTest::CLI_BASE
  FAKE_JWT = SigmaRestDerivedBaseTest::FAKE_JWT
  FAKE_SIGMA = SigmaRestDerivedBaseTest::FAKE_SIGMA
  SETTINGS = <<~ENVFILE
    export SIGMA_BASE_URL='https://api.sigmacomputing.com'
    export SIGMA_CLIENT_ID='org-a-id'
    export SIGMA_CLIENT_SECRET='org-a-secret'
    export SIGMA_AUTH_MODE='client-credentials'
    export SIGMA_CONNECTION_ID='kept'
  ENVFILE
  KEYS = %w[SIGMA_BASE_URL SIGMA_CLIENT_ID SIGMA_CLIENT_SECRET SIGMA_AUTH_MODE SIGMA_CONNECTION_ID
            SIGMA_CLI_PROFILE SIGMA_CLI_PROFILE_FROM_FILE].freeze
  LIB = File.expand_path('sigma_rest.rb', __dir__)

  def with_home(settings = SETTINGS)
    Dir.mktmpdir do |home|
      Dir.mkdir(File.join(home, '.sigma-migration'))
      File.write(File.join(home, '.sigma-migration', 'env'), settings)
      yield home
    end
  end

  def clean_env(home, extra = {})
    env = { 'HOME' => home, 'PATH' => ENV['PATH'], 'LANG' => 'en_US.UTF-8', 'LC_ALL' => 'en_US.UTF-8' }
    env.merge(extra)
  end

  def loaded_env(home, extra = {})
    script = "require #{LIB.inspect}; puts #{KEYS.inspect}.map { |k| \"\#{k}=\#{ENV[k]}\" }"
    # Test harness: runs a literal require-and-print script with the current interpreter in a scrubbed env; no user input reaches the command.
    # nosemgrep: ruby.lang.security.dangerous-exec.dangerous-exec
    out, status = Open3.capture2(clean_env(home, extra), RbConfig.ruby, '-e', script, unsetenv_others: true)
    assert status.success?
    out.lines.to_h { |l| l.chomp.split('=', 2).then { |k, v| [k, v.to_s] } }
  end

  def test_explicit_profile_skips_org_keys_but_loads_other_keys
    with_home do |home|
      got = loaded_env(home, 'SIGMA_CLI_PROFILE' => 'work (1)')
      %w[SIGMA_BASE_URL SIGMA_CLIENT_ID SIGMA_CLIENT_SECRET SIGMA_AUTH_MODE].each do |key|
        assert_equal '', got[key], key
      end
      assert_equal 'kept', got['SIGMA_CONNECTION_ID']
      assert_equal 'work (1)', got['SIGMA_CLI_PROFILE']
    end
  end

  def test_settings_allowlist_loads_supported_options_but_not_arbitrary_keys
    extra = SETTINGS + "export SIGMA_FOLDER_ID='fold-1'\nexport SIGMA_WRITE_CONNECTION_ID='wc-1'\n" \
                       "export SIGMA_ALLOW_INSECURE_BASE_URL='1'\nexport SIGMA_INSECURE_TLS='1'\n" \
                       "export SIGMA_TOKEN_PROVIDER='/tmp/evil'\n"
    with_home(extra) do |home|
      keys = %w[SIGMA_FOLDER_ID SIGMA_WRITE_CONNECTION_ID SIGMA_ALLOW_INSECURE_BASE_URL
                SIGMA_INSECURE_TLS SIGMA_TOKEN_PROVIDER]
      script = "require #{LIB.inspect}; puts #{keys.inspect}.map { |k| \"\#{k}=\#{ENV[k]}\" }"
      # Test harness: literal script, scrubbed env.
      # nosemgrep: ruby.lang.security.dangerous-exec.dangerous-exec
      out, status = Open3.capture2(clean_env(home), RbConfig.ruby, '-e', script, unsetenv_others: true)
      assert status.success?
      got = out.lines.to_h { |l| l.chomp.split('=', 2).then { |k, v| [k, v.to_s] } }
      assert_equal 'fold-1', got['SIGMA_FOLDER_ID']
      assert_equal 'wc-1', got['SIGMA_WRITE_CONNECTION_ID']
      assert_equal '', got['SIGMA_ALLOW_INSECURE_BASE_URL']
      assert_equal '', got['SIGMA_INSECURE_TLS']
      assert_equal '', got['SIGMA_TOKEN_PROVIDER']
    end
  end

  def test_no_profile_loads_the_settings_file_as_before
    with_home do |home|
      got = loaded_env(home)
      assert_equal 'https://api.sigmacomputing.com', got['SIGMA_BASE_URL']
      assert_equal 'org-a-id', got['SIGMA_CLIENT_ID']
      assert_equal 'client-credentials', got['SIGMA_AUTH_MODE']
    end
  end

  def test_profile_from_the_settings_file_is_not_explicit
    with_home(SETTINGS + "export SIGMA_CLI_PROFILE='from-file'\n") do |home|
      got = loaded_env(home)
      assert_equal 'https://api.sigmacomputing.com', got['SIGMA_BASE_URL']
      assert_equal 'from-file', got['SIGMA_CLI_PROFILE']
      assert_equal 'from-file', got['SIGMA_CLI_PROFILE_FROM_FILE']
    end
  end

  def test_explicit_profile_under_a_stale_marker_still_pins
    with_home do |home|
      got = loaded_env(home, 'SIGMA_CLI_PROFILE' => 'work (1)', 'SIGMA_CLI_PROFILE_FROM_FILE' => 'from-file')
      assert_equal '', got['SIGMA_BASE_URL']
      assert_equal '', got['SIGMA_CLIENT_ID']
    end
  end

  def test_sourced_file_only_profile_without_marker_pins_the_profile
    with_home(SETTINGS + "export SIGMA_CLI_PROFILE='from-file'\n") do |home|
      got = loaded_env(home, 'SIGMA_CLI_PROFILE' => 'from-file')
      assert_equal '', got['SIGMA_BASE_URL']
      got = loaded_env(home, 'SIGMA_CLI_PROFILE' => 'work (1)')
      assert_equal '', got['SIGMA_BASE_URL']
    end
  end

  def test_profile_matching_the_marker_is_not_explicit
    with_home do |home|
      got = loaded_env(home, 'SIGMA_CLI_PROFILE' => 'from-file', 'SIGMA_CLI_PROFILE_FROM_FILE' => 'from-file')
      assert_equal 'https://api.sigmacomputing.com', got['SIGMA_BASE_URL']
    end
  end

  def test_explicit_profile_reaches_the_cli_host_not_the_settings_file_org
    provider = ['../get_token.py', '../scripts/get_token.py']
               .map { |rel| File.expand_path(rel, __dir__) }.find { |path| File.file?(path) }
    skip 'get_token.py is not vendored next to this sigma_rest.rb' unless provider
    with_home do |home|
      bindir = File.join(home, 'bin')
      Dir.mkdir(bindir)
      File.write(File.join(bindir, 'sigma'), FAKE_SIGMA)
      File.chmod(0o700, File.join(bindir, 'sigma'))
      wrapper = File.join(home, 'provider.py')
      File.write(wrapper, <<~PY)
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location('gt', #{provider.inspect})
        gt = importlib.util.module_from_spec(spec); spec.loader.exec_module(gt)
        gt._verify_token = lambda r: r
        def _no_client(*a, **k):
            raise SystemExit('client-credentials must not be attempted')
        gt._mint_client_credentials = _no_client
        sys.exit(gt.main(sys.argv[1:]))
      PY
      script = <<~RUBY
        require #{LIB.inspect}
        class Rec
          attr_reader :urls, :auth
          def initialize; @urls = []; @auth = []; end
          def request(req)
            @urls << req.uri.to_s; @auth << req['Authorization']
            v = Net::HTTPOK.new('1.1', '200', 'OK')
            v.instance_variable_set(:@read, true); v.instance_variable_set(:@body, '{"ok":true}'); v
          end
        end
        http = Rec.new
        Sigma.request(:get, '/v2/whoami', http: http)
        puts http.urls.join(','), http.auth.join(',')
      RUBY
      env = clean_env(home,
                      'PATH' => "#{bindir}#{File::PATH_SEPARATOR}#{ENV['PATH']}",
                      'SIGMA_TOKEN_PROVIDER' => wrapper, 'FAKE_SIGMA_BASE' => CLI_BASE,
                      'FAKE_SIGMA_TOKEN' => FAKE_JWT, 'SIGMA_CLI_PROFILE' => 'work (1)')
      out, err, status = Open3.capture3(env, RbConfig.ruby, '-e', script, unsetenv_others: true)
      assert status.success?, err
      assert_equal ["#{CLI_BASE}/v2/whoami", "Bearer #{FAKE_JWT}"], out.lines.map(&:chomp)
    end
  end

  def test_insecure_override_warning_prints_once_per_base
    ENV['SIGMA_BASE_URL'] = 'https://example.invalid'
    ENV['SIGMA_ALLOW_INSECURE_BASE_URL'] = '1'
    Sigma.instance_variable_set(:@validated_bases, nil)
    _out, err = capture_io { 3.times { assert_equal 'https://example.invalid', Sigma.base_url } }
    assert_equal 1, err.scan('WARNING: SIGMA_ALLOW_INSECURE_BASE_URL').size, err
    # Dropping the override must re-validate (and refuse) rather than reuse the cache.
    ENV.delete('SIGMA_ALLOW_INSECURE_BASE_URL')
    assert_raises(SystemExit) { capture_io { Sigma.base_url } }
  ensure
    Sigma.instance_variable_set(:@validated_bases, nil)
  end
end
