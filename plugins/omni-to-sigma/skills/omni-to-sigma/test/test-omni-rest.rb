#!/usr/bin/env ruby
# frozen_string_literal: true
# Offline tests for OmniRest.base_url scheme / loopback policy (no network).
#
#   ruby test/test-omni-rest.rb

require 'minitest/autorun'
require_relative '../scripts/lib/omni_rest'

class OmniRestBaseUrlTest < Minitest::Test
  LOOPBACK_URLS = %w[http://localhost:8080 http://LOCALHOST:8080 http://127.0.0.1:8080 http://127.0.0.2:8080
                     http://[::1]:8080 http://foo.localhost:8080].freeze

  def with_env(url, opt_in)
    old = [ENV['OMNI_BASE_URL'], ENV['OMNI_ALLOW_LOCAL_HTTP']]
    ENV['OMNI_BASE_URL'] = url
    opt_in.nil? ? ENV.delete('OMNI_ALLOW_LOCAL_HTTP') : ENV['OMNI_ALLOW_LOCAL_HTTP'] = opt_in
    yield
  ensure
    old[0].nil? ? ENV.delete('OMNI_BASE_URL') : ENV['OMNI_BASE_URL'] = old[0]
    old[1].nil? ? ENV.delete('OMNI_ALLOW_LOCAL_HTTP') : ENV['OMNI_ALLOW_LOCAL_HTTP'] = old[1]
  end

  def test_https_is_accepted
    with_env('https://acme.omniapp.co', nil) { assert_equal 'https://acme.omniapp.co', OmniRest.base_url }
  end

  def test_loopback_http_forms_need_the_opt_in
    LOOPBACK_URLS.each do |url|
      with_env(url, '1') { assert_equal url, OmniRest.base_url }
      with_env(url, nil) do
        e = assert_raises(OmniRest::Error, url) { OmniRest.base_url }
        assert_match(/OMNI_ALLOW_LOCAL_HTTP=1/, e.message)
      end
    end
  end

  def test_remote_http_gets_the_plain_http_message_without_the_opt_in_hint
    %w[http://acme.omniapp.co http://localhost.evil.com http://128.0.0.1].each do |url|
      with_env(url, '1') do
        e = assert_raises(OmniRest::Error, url) { OmniRest.base_url }
        assert_match(/plain HTTP to a remote server, which is not supported/, e.message)
        assert_match(%r{https://}, e.message)
        refute_match(/ALLOW_LOCAL_HTTP/, e.message)
      end
    end
  end
end
