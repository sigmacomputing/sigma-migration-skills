#!/usr/bin/env ruby
# frozen_string_literal: true

# Runs the powerbi-to-sigma dm-resolver over a converter output, the way migrate-powerbi.rb does
# (integer date keys come from the model's own column types), and writes the resolved data model
# plus the resolver's audit log.
#
# usage: resolve_dm.rb <skill-dir> <model.bim> <converter-output.json> <resolved-dm.json> <resolver-log.json>
require 'json'
require 'set'

skill, model_path, input, out_dm, out_log = ARGV
abort 'usage: resolve_dm.rb <skill-dir> <model.bim> <converter-output.json> <resolved-dm.json> <resolver-log.json>' unless out_log

require File.join(skill, 'scripts', 'lib', 'pbi_dm_resolver')

doc = JSON.parse(File.read(input))
dm = doc['model'] || doc['sigmaDataModel'] || doc
log = PbiDmResolver.resolve!(dm, date_key_columns: PbiDmResolver.date_key_columns_from_tmsl(JSON.parse(File.read(model_path))))
File.write(out_dm, JSON.pretty_generate(dm))
File.write(out_log, JSON.pretty_generate(log))
