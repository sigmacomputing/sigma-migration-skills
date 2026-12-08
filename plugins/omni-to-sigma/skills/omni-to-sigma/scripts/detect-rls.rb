#!/usr/bin/env ruby
# frozen_string_literal: true
# Scan an Omni model directory for row- and column-level security.
# Read-only. Exit 0 always (detection never blocks). --strict exits 2 when
# any finding is present so a gate can require an explicit ack.
#
#   ruby scripts/detect-rls.rb --model-dir <dir> [--out rls.json] [--strict]

require 'json'
require 'optparse'
require 'yaml'

KEY_KINDS = {
  'access_filters' => 'access_filter',
  'default_topic_access_filters' => 'default_topic_access_filter',
  'access_grants' => 'access_grant',
  'required_access_grants' => 'required_access_grant'
}.freeze

# Structured pass: walk the parsed YAML AST (every document of a stream, every
# mapping at any depth, including inside sequences and flow mappings). Walking
# nodes instead of building Ruby objects means no tag/alias handling and no
# safe_load signature differences across Psych versions. Returns an Array of
# kinds, or nil when the file does not parse.
def ast_kinds(text)
  kinds = []
  walk = lambda do |node|
    if node.is_a?(Psych::Nodes::Mapping)
      node.children.each_slice(2) do |k, v|
        kinds << KEY_KINDS[k.value] if k.is_a?(Psych::Nodes::Scalar) && KEY_KINDS.key?(k.value)
        walk.call(k)
        walk.call(v) if v
      end
    elsif node.is_a?(Psych::Nodes::Scalar)
      kinds << 'mustache_attribute' if node.value.include?('{{') && node.value.include?('omni_attributes')
    elsif node.respond_to?(:children) && node.children
      node.children.each { |c| walk.call(c) }
    end
  end
  walk.call(Psych.parse_stream(text))
  kinds.uniq
rescue StandardError
  nil
end

# The pre-anchoring detector: any occurrence of the key text. Over-reports
# (comments, prose) but never misses; used only when the file will not parse.
def substring_kinds(text)
  kinds = []
  kinds << 'access_filter' if text =~ /access_filters:/
  kinds << 'default_topic_access_filter' if text =~ /default_topic_access_filters:/
  kinds << 'access_grant' if text =~ /access_grants:/
  kinds << 'required_access_grant' if text =~ /required_access_grants:/
  kinds << 'mustache_attribute' if text.include?('{{') && text =~ /omni_attributes/
  kinds
end

FINDING_SIGMA = {
  'access_filter' => 'RLS user attribute + element filter',
  'default_topic_access_filter' => 'RLS on every topic',
  'access_grant' => 'CLS / visibility (partial; | and & grants need a rule)',
  'required_access_grant' => 'CLS on topic or field',
  'mustache_attribute' => 'fail-loud — not translated into a formula'
}.freeze

# A file that parses is judged only by its parsed YAML: that is how Omni reads
# it, so a key is a rule exactly when the parser sees a key, and comments or
# quoted prose that merely mention one never are. A file that does not parse
# falls back to the unanchored substring scan (reports more, never crashes).
def findings_for(path, text)
  kinds = ast_kinds(text) || substring_kinds(text)
  FINDING_SIGMA.keys.select { |k| kinds.include?(k) }.map do |k|
    { 'kind' => k, 'file' => path, 'sigma' => FINDING_SIGMA[k] }
  end
end

def structured(dir)
  filters = []
  grants = []
  Dir.glob(File.join(dir, '**', '*')).sort.each do |path|
    next unless File.file?(path)
    next unless path =~ /\.(yaml|view|topic)\z/ || File.basename(path) =~ /\A(model|relationships)\z/
    doc = begin
      text = File.read(path)
      begin
        YAML.safe_load(text, aliases: true)
      rescue ArgumentError
        YAML.safe_load(text, [], [], true)
      end
    rescue StandardError
      nil # unparseable: findings_for still reports it via the substring scan
    end
    next unless doc.is_a?(Hash)
    Array(doc['access_filters']).each do |row|
      next unless row.is_a?(Hash)
      filters << row.merge('file' => path.sub(%r{\A#{Regexp.escape(dir)}/?}, ''))
    end
    grants_node = doc['access_grants']
    next unless grants_node.is_a?(Hash)
    grants_node.each do |name, spec|
      spec = {} unless spec.is_a?(Hash)
      grants << { 'name' => name, 'user_attribute' => spec['user_attribute'], 'allowed_values' => spec['allowed_values'],
                  'file' => path.sub(%r{\A#{Regexp.escape(dir)}/?}, '') }
    end
  end
  { 'access_filters' => filters, 'access_grants' => grants }
end

if __FILE__ == $PROGRAM_NAME
  opts = {}
  OptionParser.new do |o|
    o.on('--model-dir DIR') { |v| opts[:dir] = v }
    o.on('--out PATH') { |v| opts[:out] = v }
    o.on('--strict') { opts[:strict] = true }
  end.parse!(ARGV)
  abort 'missing --model-dir' if opts[:dir].to_s.empty?
  hits = []
  Dir.glob(File.join(opts[:dir], '**', '*')).sort.each do |path|
    next unless File.file?(path)
    rel = path.sub(%r{\A#{Regexp.escape(File.expand_path(opts[:dir]))}/?}, '')
    hits.concat(findings_for(rel, File.read(path)))
  end
  report = structured(File.expand_path(opts[:dir])).merge(
    'findings' => hits,
    'summary' => {
      'findings' => hits.length,
      'access_filters' => hits.count { |h| h['kind'] == 'access_filter' },
      'access_grants' => hits.count { |h| h['kind'] == 'access_grant' }
    }
  )
  json = JSON.pretty_generate(report)
  if opts[:out]
    File.write(opts[:out], json + "\n")
  else
    puts json
  end
  warn "detect-rls: #{hits.length} finding(s)"
  exit 2 if opts[:strict] && !hits.empty?
end
