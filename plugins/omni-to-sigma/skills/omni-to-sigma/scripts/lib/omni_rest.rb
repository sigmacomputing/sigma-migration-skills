# frozen_string_literal: true
# Bearer-Auth REST client for the Omni Analytics API (<org>.omniapp.co).
# Supports rate-limit Retry-After backoff on 429 and JSON / raw responses.

require 'net/http'
require 'json'
require 'uri'
require 'ipaddr'

module OmniRest
  class Error < StandardError; end

  module_function

  # True for localhost, *.localhost, and any loopback IP (127.0.0.0/8, ::1; brackets ok).
  def loopback_host?(host)
    h = host.to_s.downcase.sub(/\A\[(.*)\]\z/, '\1').chomp('.')
    return false if h.empty?
    return true if h == 'localhost' || h.end_with?('.localhost')
    IPAddr.new(h).loopback?
  rescue IPAddr::Error, ArgumentError
    false
  end

  def base_url
    raw = ENV.fetch('OMNI_BASE_URL') { raise Error, 'OMNI_BASE_URL not set' }.to_s.strip
    raise Error, 'OMNI_BASE_URL is empty' if raw.empty?
    uri = URI.parse(raw)
    loopback = loopback_host?(uri.hostname)
    local_http = uri.scheme == 'http' && loopback && ENV['OMNI_ALLOW_LOCAL_HTTP'] == '1'
    unless uri.host && (uri.scheme == 'https' || local_http)
      if uri.scheme == 'http' && !loopback
        raise Error, 'OMNI_BASE_URL uses plain HTTP to a remote server, which is not supported. Use https://.'
      end
      raise Error, 'OMNI_BASE_URL requires HTTPS. For a local test server, explicitly enable OMNI_ALLOW_LOCAL_HTTP=1.'
    end
    raw.chomp('/')
  rescue URI::InvalidURIError
    raise Error, 'OMNI_BASE_URL must be a valid HTTPS URL'
  end

  def token
    tok = ENV.fetch('OMNI_API_TOKEN') { raise Error, 'OMNI_API_TOKEN not set' }.to_s.strip
    raise Error, 'OMNI_API_TOKEN is empty' if tok.empty?
    tok
  end

  def build_uri(path, query = nil)
    rel = path.to_s.start_with?('/') ? path.to_s : "/#{path}"
    uri = URI("#{base_url}#{rel}")
    if query && !query.empty?
      extra = URI.encode_www_form(query)
      uri.query = uri.query ? "#{uri.query}&#{extra}" : extra
    end
    uri
  end

  def http_for(uri)
    h = Net::HTTP.new(uri.host, uri.port)
    h.use_ssl = (uri.scheme == 'https')
    h.read_timeout = 120
    h
  end

  def retry_after_seconds(res)
    Integer(res['Retry-After'])
  rescue ArgumentError, TypeError
    2
  end

  def get(path, query: nil, _retried: false)
    uri = build_uri(path, query)
    req = Net::HTTP::Get.new(uri)
    req['Authorization'] = "Bearer #{token}"
    req['Accept'] = 'application/json'
    res = http_for(uri).request(req)
    handle(res)
  rescue Error
    raise unless res && res.code.to_i == 429 && !_retried
    sleep(retry_after_seconds(res))
    get(path, query: query, _retried: true)
  end

  def post(path, body:, _retried: false)
    uri = build_uri(path)
    req = Net::HTTP::Post.new(uri)
    req['Authorization'] = "Bearer #{token}"
    req['Content-Type'] = 'application/json'
    req['Accept'] = 'application/json'
    req.body = body.is_a?(String) ? body : JSON.generate(body)
    res = http_for(uri).request(req)
    handle(res)
  rescue Error
    raise unless res && res.code.to_i == 429 && !_retried
    sleep(retry_after_seconds(res))
    post(path, body: body, _retried: true)
  end

  def handle(res, parse: true)
    code = res.code.to_i
    raise Error, "#{res.code}: #{res.body}" unless code.between?(200, 299)
    return (parse ? {} : '') if res.body.nil? || res.body.empty?
    parse ? JSON.parse(res.body) : res.body
  end
end
