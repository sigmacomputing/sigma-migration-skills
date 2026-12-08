#!/usr/bin/env ruby
# frozen_string_literal: true
# Unit tests for detect-rls.rb findings: real access rules are found, YAML
# comments and prose are not.
#
#   ruby test/test-detect-rls.rb

require 'json'
require 'open3'
require 'tmpdir'

SCRIPT = File.expand_path('../scripts/detect-rls.rb', __dir__)

$failures = 0
def eq(a, b, m)
  if a == b
    puts "  ok: #{m}"
  else
    $failures += 1
    puts "  FAIL: #{m}\n    exp #{b.inspect}\n    got #{a.inspect}"
  end
end

# Run the detector (script path overridable to prove fail-before) on one file.
def kinds(body, name = 'model.yaml')
  Dir.mktmpdir do |dir|
    File.write(File.join(dir, name), body)
    out, err, _st = Open3.capture3(RbConfig.ruby, ENV['DETECT_RLS'] || SCRIPT, '--model-dir', dir)
    abort(err) if out.empty?
    JSON.parse(out)['findings'].map { |f| f['kind'] }.sort
  end
end

puts '== comments and prose are not access rules =='
eq(kinds("# we do not use access_filters: or access_grants: yet\n# {{ omni_attributes.x }} later\nname: demo\n"),
   [], 'full-line comments produce no findings')
eq(kinds("name: demo # access_filters: coming, access_grants: later\n"), [], 'trailing comments produce no findings')
eq(kinds(%(description: "We plan access_filters: and access_grants: next quarter"\n)), [], 'quoted prose produces no findings')
eq(kinds(%(description: "Example config: { access_filters: [] }"\n)), [],
   'flow-mapping syntax inside quoted prose produces no findings')
eq(kinds("description: |\n  Notes:\n  access_grants: are not used\n  access_filters: neither\nname: demo\n"), [],
   'block-scalar prose produces no findings')
eq(kinds("label: \"a # b\"\nnote: don't # access_filters: x\n"), [], 'quote handling does not leak comment text')

puts '== real rules are still found =='
eq(kinds("access_filters:\n  - field: users.region\n    user_attribute: region\n"), %w[access_filter], 'top-level access_filters')
eq(kinds("topics:\n  orders:\n    access_filters:\n      - field: a\n"), %w[access_filter], 'nested access_filters')
eq(kinds("access_grants:\n  g:\n    user_attribute: r\n"), %w[access_grant], 'access_grants')
eq(kinds("fields:\n  x:\n    required_access_grants: [g]\n"), %w[required_access_grant], 'required_access_grants')
eq(kinds("default_topic_access_filters:\n  - field: a\n"), %w[default_topic_access_filter], 'default_topic_access_filters')
eq(kinds("sql: CASE WHEN {{ omni_attributes.region }} = 'all' THEN 1 END\n", 'u.view'), %w[mustache_attribute],
   'attribute mustache in SQL')
eq(kinds("sql: |\n  CASE WHEN {{ omni_attributes.region }} = 'a' THEN 1 END\n", 'u.view'), %w[mustache_attribute],
   'attribute mustache in block-scalar SQL')
eq(kinds("access_filters: # RLS by region\n  - field: a\n"), %w[access_filter], 'trailing comment after a real key')
eq(kinds("access_grants: # CLS\n  g: {}\n"), %w[access_grant], 'trailing comment after access_grants')
eq(kinds("topic: {access_filters: [{field: a}]}\n"), %w[access_filter], 'flow-style key')
eq(kinds("- access_grants:\n    g: {}\n"), %w[access_grant], 'key after a sequence marker')

puts '== union with the structured pass: no false negatives =='
eq(kinds("dimensions:\n  - sql: |\n      ${TABLE}.revenue\n    required_access_grants: [finance]\n"), %w[required_access_grant],
   'sibling key after a block scalar inside a sequence item')
eq(kinds(%(revenue: { sql: "${TABLE}.revenue", required_access_grants: [finance] }\n)), %w[required_access_grant],
   'flow mapping whose value contains a closing brace')
eq(kinds("name: a\n---\naccess_grants:\n  g: {}\n"), %w[access_grant], 'second document of a --- stream')
eq(kinds("access_filters:\n  - field: [unclosed\n"), %w[access_filter], 'unparseable file falls back to substring scan, no crash')
eq(kinds("# note: access_grants: later\nname: demo\n"), [], 'parsed file with only a comment still has no findings')
eq(kinds(%(description: "{ access_filters: none here }"\n)), [], 'flow-looking text inside a quoted scalar is not a key')
eq(kinds(%(label: 'see {access_grants: [x]} in the docs'\n)), [], 'single-quoted flow-looking prose is not a key')

puts "\n#{$failures.zero? ? 'ALL PASS' : "#{$failures} FAILURE(S)"}"
exit($failures.zero? ? 0 : 1)
