# frozen_string_literal: true

# Plugin-local twin of the "explicit SIGMA_CLI_PROFILE pins the org" rule the
# shared Ruby client (lib/sigma_rest.rb) evaluates inline at require time.
#
# An explicit profile chooses the Sigma org and its host, so nothing may copy the
# settings file's org-selecting keys (base URL, client credentials) into the
# environment afterwards. migrate-tableau.rb's credential gate refills those keys
# from ~/.sigma-migration/env when they are empty; it asks this module first.
#
module SigmaProfilePin
  module_function

  def pinned?(env = ENV)
    profile = env['SIGMA_CLI_PROFILE'].to_s.strip
    !profile.empty? && profile != env['SIGMA_CLI_PROFILE_FROM_FILE'].to_s.strip
  end
end
