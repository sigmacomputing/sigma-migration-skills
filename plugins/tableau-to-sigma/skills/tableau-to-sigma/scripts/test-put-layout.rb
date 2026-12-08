#!/usr/bin/env ruby
# test-put-layout.rb — put-layout.rb must REPAIR `navigate` button targets at
# publish time (Task 5). Two page-id schemes coexist in this codebase —
# build-workbook-spec.rb:177 "page-<slug>" vs mechanical-specs.rb:1881
# "page-dash-<N>" (array index, the orchestrated pipeline customers run) — so
# build-charts-from-signals.rb cannot know the final page id when it emits a
# `navigate` action. It emits a PROVISIONAL target.page and records the
# human-readable dashboard/page NAME on the <out>-actions-emitted.json
# manifest (`targetPageName`, keyed by `actionId`). put-layout.rb must, after
# publish, resolve that name against the live spec's pages and rewrite
# target.page — through the SAME page_id_by_name lookup the existing
# nav.invalid URL rewrite uses (not a second one).
#
# AMENDMENT NOTE: an earlier version of this plan told put-layout.rb to SKIP
# buttons carrying a `navigate` effect, on the (false) assumption their page
# ids were already correct at build time. That is wrong and is NOT what this
# test (or the implementation it pins) does — buttons with `navigate` are
# never skipped; their target is repaired.
#
# Loopback WEBrick over http:// (same harness as test-put-layout-prune.rb) —
# offline, creds-free. Run: ruby scripts/test-put-layout.rb
require 'webrick'
require 'json'
require 'tmpdir'
require 'open3'

$fails = []
def check(cond, msg)
  $fails << msg unless cond
  puts "  #{cond ? 'PASS' : 'FAIL'}  #{msg}"
end

SCRIPT = File.expand_path('put-layout.rb', __dir__)

def run_case(live_spec, layout_xml, manifest_entries, band_patches = nil)
  Dir.mktmpdir do |work|
    put_bodies = []
    srv = WEBrick::HTTPServer.new(Port: 0, BindAddress: '127.0.0.1',
                                  Logger: WEBrick::Log.new(File::NULL), AccessLog: [])
    port = srv.config[:Port]
    srv.mount_proc('/') do |req, res|
      if req.request_method == 'GET' && req.query_string.to_s.include?('includeContents=true')
        res.body = JSON.generate(live_spec)
      elsif req.request_method == 'GET'
        # workbook metadata GET (used by the nav.invalid URL rewrite, unrelated
        # to this test, but put-layout.rb always issues it once nav-buttons.json
        # exists) — a URL keeps that code path harmless here.
        res.body = JSON.generate('url' => "http://127.0.0.1:#{port}/wb")
      else # PUT
        put_bodies << req.body
        res.body = { 'workbookId' => 'wb-test' }.to_json
      end
      res['Content-Type'] = 'application/json'
      res.status = 200
    end
    th = Thread.new { srv.start }

    File.write(File.join(work, 'auth.json'),
               { 'SIGMA_API_TOKEN' => 'filetok', 'SIGMA_BASE_URL' => "http://127.0.0.1:#{port}" }.to_json)
    layout = File.join(work, 'layout.xml')
    File.write(layout, layout_xml, encoding: 'UTF-8')
    manifest_path = layout.sub(/\.xml$/, '') + '-actions-emitted.json'
    File.write(manifest_path, JSON.generate(manifest_entries))
    File.write("#{layout}.kpi-band-style.json", JSON.generate(band_patches)) if band_patches

    # auth.json points at a loopback stub, which the shared client refuses without the opt-in.
    scrub = { 'SIGMA_API_TOKEN' => nil, 'SIGMA_BASE_URL' => nil,
              'SIGMA_CLIENT_ID' => nil, 'SIGMA_CLIENT_SECRET' => nil, 'HOME' => work,
              'SIGMA_ALLOW_INSECURE_BASE_URL' => '1' }
    out, st = Open3.capture2e(scrub.merge('SIGMA_WORKDIR' => work),
                              'ruby', SCRIPT, '--workbook', 'wb-test', '--layout', layout)

    put_bodies_parsed = put_bodies.map do |b|
      raw = JSON.parse(b) rescue {}
      raw['contents'].is_a?(Hash) ? raw['contents'] : raw
    end
    [st, out, put_bodies_parsed]
  end
end

def elements_from_spec(spec)
  spec['elements'] || spec.fetch('pages', []).flat_map { |page| page['elements'] || [] }
end

# ---------------------------------------------------------------------------
puts 'Case 1 - navigate target repaired by name to the DIFFERENT live page id'
# The button was emitted with a PROVISIONAL target 'page-wrong-slug' (as
# build-charts-from-signals.rb would under the page-<slug> scheme), but the
# orchestrated pipeline actually assigned this page 'page-dash-2' by array
# index — the exact page-id-scheme mismatch the amendment describes.
LAYOUT_XML_1 = <<~XML
  <Page type="grid" gridTemplateColumns="repeat(24, 1fr)" gridTemplateRows="auto" id="page-dash-1">
  <Element elementId="btn-10" gridColumn="1 / 25" gridRow="1 / 3"/>
  </Page>
  <Page type="grid" gridTemplateColumns="repeat(24, 1fr)" gridTemplateRows="auto" id="page-dash-2">
  </Page>
XML
MANIFEST_1 = [
  { 'actionId' => 'act-btn-10-1', 'hostElementId' => 'btn-10', 'trigger' => 'on-click',
    'effects' => [{ 'effect' => 'navigate', 'target' => { 'type' => 'page', 'page' => 'page-wrong-slug' } }],
    'targetPageName' => 'Detail View',
    'source' => { 'kind' => 'nav-button', 'caption' => 'Details' } }
].freeze
LIVE_SPEC_1_WITH_BUTTON = {
  'workbookId' => 'wb-test',
  'contents' => {
    'schemaVersion' => 1,
    'kind' => 'workbook',
    'pages' => [
      { 'id' => 'page-dash-1', 'name' => 'Overview' },
      { 'id' => 'page-dash-2', 'name' => 'Detail View' }
    ],
    'elements' => [
      { 'id' => 'btn-10', 'kind' => 'button', 'text' => 'Details',
        'actions' => [{ 'id' => 'act-btn-10-1', 'trigger' => 'on-click',
                        'effects' => [{ 'effect' => 'navigate',
                                        'target' => { 'type' => 'page', 'page' => 'page-wrong-slug' } }] }] }
    ],
    'layout' => LAYOUT_XML_1
  }
}.freeze

st1, out1, puts1 = run_case(LIVE_SPEC_1_WITH_BUTTON, LAYOUT_XML_1, MANIFEST_1)
check(st1.exitstatus == 0, 'exits 0')
check(puts1.length == 1, 'exactly one PUT sent')
btn1 = elements_from_spec(puts1.first || {}).find { |e| e['id'] == 'btn-10' }
eff1 = btn1 && (btn1['actions'] || []).first&.dig('effects', 0)
# Assert on the REPAIRED spec that came back over the wire, not on a locally
# constructed expectation.
check(!eff1.nil? && eff1['target']['page'] == 'page-dash-2',
      'navigate target.page repaired to page-dash-2 (the id of the page named "Detail View")')
check(!eff1.nil? && eff1['target']['page'] != 'page-wrong-slug',
      'target.page is no longer the provisional page-wrong-slug')
check(out1.include?('navigate targets: 1 button action(s) repaired'), 'repair reported on stdout')
puts out1 unless st1.exitstatus == 0

puts
puts 'Case 2 - unresolvable targetPageName: warn loudly, do not crash, leave provisional value in place'
MANIFEST_2 = [
  { 'actionId' => 'act-btn-10-1', 'hostElementId' => 'btn-10', 'trigger' => 'on-click',
    'effects' => [{ 'effect' => 'navigate', 'target' => { 'type' => 'page', 'page' => 'page-wrong-slug' } }],
    'targetPageName' => 'Nonexistent Page',
    'source' => { 'kind' => 'nav-button', 'caption' => 'Details' } }
].freeze

st2, out2, puts2 = run_case(LIVE_SPEC_1_WITH_BUTTON, LAYOUT_XML_1, MANIFEST_2)
check(st2.exitstatus == 0, 'exits 0 (unresolved target is a warning, not a crash)')
btn2 = elements_from_spec(puts2.first || {}).find { |e| e['id'] == 'btn-10' }
eff2 = btn2 && (btn2['actions'] || []).first&.dig('effects', 0)
check(!eff2.nil? && eff2['target']['page'] == 'page-wrong-slug',
      'provisional target.page left in place (page-wrong-slug) when the name does not resolve')
check(out2.include?('WARN') && out2.include?('act-btn-10-1') && out2.include?('Nonexistent Page'),
      'a clear WARN names both the action and the unresolved page name')
check(!out2.include?('navigate targets: 1 button'), 'no repair claimed on stdout for the unresolved case')
puts out2 unless st2.exitstatus == 0

puts
puts 'Case 3 - --apply-pivot-totals with no --layout accepts a valid empty workbook'
# The released workbook-code contract requires pages, elements, and layout.
# Exercise the totals-only ship pass with their valid empty values; malformed
# readbacks are now intentionally rejected by put-layout's pre-PUT validator.
Dir.mktmpdir do |work|
  put_bodies = []
  srv = WEBrick::HTTPServer.new(Port: 0, BindAddress: '127.0.0.1',
                                Logger: WEBrick::Log.new(File::NULL), AccessLog: [])
  port = srv.config[:Port]
  srv.mount_proc('/') do |req, res|
    if req.request_method == 'GET' && req.query_string.to_s.include?('includeContents=true')
      res.body = JSON.generate(
        'contents' => {
          'schemaVersion' => 1, 'kind' => 'workbook',
          'pages' => [], 'elements' => [], 'layout' => '<Workbook/>'
        }
      )
    elsif req.request_method == 'GET'
      res.body = JSON.generate('url' => "http://127.0.0.1:#{port}/wb")
    else # PUT
      put_bodies << req.body
      res.body = { 'workbookId' => 'wb-test' }.to_json
    end
    res['Content-Type'] = 'application/json'
    res.status = 200
  end
  th = Thread.new { srv.start }

  File.write(File.join(work, 'auth.json'),
             { 'SIGMA_API_TOKEN' => 'filetok', 'SIGMA_BASE_URL' => "http://127.0.0.1:#{port}" }.to_json)

  scrub = { 'SIGMA_API_TOKEN' => nil, 'SIGMA_BASE_URL' => nil,
            'SIGMA_CLIENT_ID' => nil, 'SIGMA_CLIENT_SECRET' => nil, 'HOME' => work,
            'SIGMA_ALLOW_INSECURE_BASE_URL' => '1' } # loopback stub in auth.json
  out3, st3 = Open3.capture2e(scrub.merge('SIGMA_WORKDIR' => work),
                              'ruby', SCRIPT, '--workbook', 'wb-test',
                              '--apply-pivot-totals', '--workdir', work)

  check(st3.exitstatus == 0, "exits 0 (no --layout, valid empty workbook) — got #{st3.exitstatus}")
  check(put_bodies.length == 1, 'PUT still sent (the totals pass ran to completion, not just avoided crashing)')
  puts out3 unless st3.exitstatus == 0
end

puts
puts 'Case 4 - text-link nav button: placeholder becomes an in-workbook page link'
# Default mode (no kind:button) emits a markdown link to the nav.invalid
# placeholder. The rewrite must open the workbook ON that page (?:nodeId=),
# never the standalone /page/ view, which has no header and no page tabs.
Dir.mktmpdir do |work|
  put_bodies = []
  srv = WEBrick::HTTPServer.new(Port: 0, BindAddress: '127.0.0.1',
                                Logger: WEBrick::Log.new(File::NULL), AccessLog: [])
  port = srv.config[:Port]
  live = {
    'workbookId' => 'wb-test',
    'contents' => {
      'schemaVersion' => 1, 'kind' => 'workbook',
      'pages' => [{ 'id' => 'page-dash-1', 'name' => 'Overview' }, { 'id' => 'page-dash-2', 'name' => 'Detail View' }],
      'elements' => [{ 'id' => 'btn-10', 'kind' => 'text',
                       'body' => '<p style="text-align: center">[**Details**](https://nav.invalid/#page=Detail%20View)</p>' }],
      'layout' => LAYOUT_XML_1
    }
  }
  srv.mount_proc('/') do |req, res|
    if req.request_method == 'GET' && req.query_string.to_s.include?('includeContents=true')
      res.body = JSON.generate(live)
    elsif req.request_method == 'GET'
      res.body = JSON.generate('url' => 'https://app.example.test/org/workbook/AbC123')
    else
      put_bodies << req.body
      res.body = { 'workbookId' => 'wb-test' }.to_json
    end
    res['Content-Type'] = 'application/json'
    res.status = 200
  end
  Thread.new { srv.start }
  File.write(File.join(work, 'auth.json'),
             { 'SIGMA_API_TOKEN' => 'filetok', 'SIGMA_BASE_URL' => "http://127.0.0.1:#{port}" }.to_json)
  layout = File.join(work, 'layout.xml')
  File.write(layout, LAYOUT_XML_1, encoding: 'UTF-8')
  File.write(File.join(work, 'layout-nav-buttons.json'),
             JSON.generate([{ 'element_id' => 'btn-10', 'dashboard' => 'Overview', 'target_page_name' => 'Detail View' }]))
  scrub = { 'SIGMA_API_TOKEN' => nil, 'SIGMA_BASE_URL' => nil,
            'SIGMA_CLIENT_ID' => nil, 'SIGMA_CLIENT_SECRET' => nil, 'HOME' => work,
            'SIGMA_ALLOW_INSECURE_BASE_URL' => '1' } # loopback stub in auth.json
  out4, st4 = Open3.capture2e(scrub.merge('SIGMA_WORKDIR' => work),
                              'ruby', SCRIPT, '--workbook', 'wb-test', '--layout', layout)
  srv.shutdown
  body = put_bodies.map { |b| JSON.parse(b) rescue {} }.map { |r| r['contents'] || r }
                   .flat_map { |d| elements_from_spec(d) }.find { |e| e['id'] == 'btn-10' }.to_h['body'].to_s
  check(st4.exitstatus == 0, "exits 0 — got #{st4.exitstatus}")
  check(body.include?('(https://app.example.test/org/workbook/AbC123?:nodeId=page-dash-2)'),
        "nav link opens the workbook on the target page (got #{body[/\(([^)]*)\)/, 1].inspect})")
  check(!body.include?('/page/'), 'nav link is not the standalone /page/ view')
  puts out4 unless st4.exitstatus == 0
end

# ---------------------------------------------------------------------------
puts 'Case C6 - band KPI restyle applied only to the KPIs named in the layout sidecar'
LIVE_C6 = {
  'workbookId' => 'wb-test',
  'contents' => { 'schemaVersion' => 1, 'kind' => 'workbook', 'pages' => [{ 'id' => 'page-dash-1', 'name' => 'O' }],
                  'elements' => [
                    { 'id' => 'k1', 'kind' => 'kpi-chart', 'layout' => { 'anchor' => 'middle' } },
                    { 'id' => 'k2', 'kind' => 'kpi-chart', 'layout' => { 'anchor' => 'middle' } }
                  ], 'layout' => '' }
}.freeze
XML_C6 = %(<Page type="grid" gridTemplateColumns="repeat(24, 1fr)" gridTemplateRows="auto" id="page-dash-1">\n<Element elementId="k1" gridColumn="1 / 13" gridRow="1 / 5"/>\n<Element elementId="k2" gridColumn="13 / 25" gridRow="1 / 5"/>\n</Page>\n)
patch = { 'k1' => { 'style' => { 'backgroundColor' => 'transparent', 'borderRadius' => 'square', 'borderWidth' => 0 },
                    'layout' => { 'anchor' => 'center', 'titleOrient' => 'top' } } }
stc, _outc, putc = run_case(LIVE_C6, XML_C6, [], patch)
elc = elements_from_spec(putc.first || {})
check(stc.exitstatus == 0, 'exits 0')
check(elc.find { |e| e['id'] == 'k1' }.to_h.dig('style', 'backgroundColor') == 'transparent', 'listed KPI restyled flat')
check(elc.find { |e| e['id'] == 'k2' }.to_h['style'].nil?, 'unlisted KPI keeps its card style')

# ---------------------------------------------------------------------------
puts 'Case C16 - map title patch: hidden own title + text, only for the listed map'
LIVE_C16 = {
  'workbookId' => 'wb-test',
  'contents' => { 'schemaVersion' => 1, 'kind' => 'workbook', 'pages' => [{ 'id' => 'page-dash-1', 'name' => 'O' }],
                  'elements' => [
                    { 'id' => 'm1', 'kind' => 'region-map', 'name' => 'Sales Map' },
                    { 'id' => 'm2', 'kind' => 'point-map', 'name' => 'Other Map' }
                  ], 'layout' => '' }
}.freeze
XML_C16 = %(<Page type="grid" gridTemplateColumns="repeat(24, 1fr)" gridTemplateRows="auto" id="page-dash-1">\n<Element elementId="m1" gridColumn="1 / 13" gridRow="1 / 15"/>\n<Element elementId="m2" gridColumn="13 / 25" gridRow="1 / 15"/>\n</Page>\n)
patch16 = { 'm1' => { 'name' => { 'visibility' => 'hidden', 'text' => 'Sales Map' } } }
st16, _out16, put16 = run_case(LIVE_C16, XML_C16, [], patch16)
el16 = elements_from_spec(put16.first || {})
check(st16.exitstatus == 0, 'exits 0')
check(el16.find { |e| e['id'] == 'm1' }['name'] == { 'visibility' => 'hidden', 'text' => 'Sales Map' }, 'listed map has its own title hidden, text kept')
check(el16.find { |e| e['id'] == 'm2' }['name'] == 'Other Map', 'unlisted map keeps its title')

puts 'Case C14 - chart legend patch: pruned legend control gives the chart its own legend back'
# The restored legend REPLACES the hidden one ({position} only): Sigma rejects {visibility:hidden} mixed with content
# (live probe, plan C live regression R1), so put-layout must never merge the two.
LIVE_C14 = {
  'workbookId' => 'wb-test',
  'contents' => { 'schemaVersion' => 1, 'kind' => 'workbook', 'pages' => [{ 'id' => 'page-dash-1', 'name' => 'O' }],
                  'elements' => [
                    { 'id' => 'c1', 'kind' => 'bar-chart', 'name' => 'A', 'legend' => { 'visibility' => 'hidden' } },
                    { 'id' => 'c2', 'kind' => 'bar-chart', 'name' => 'B', 'legend' => { 'visibility' => 'hidden' } }
                  ], 'layout' => '' }
}.freeze
XML_C14 = %(<Page type="grid" gridTemplateColumns="repeat(24, 1fr)" gridTemplateRows="auto" id="page-dash-1">\n<Element elementId="c1" gridColumn="1 / 13" gridRow="1 / 15"/>\n<Element elementId="c2" gridColumn="13 / 25" gridRow="1 / 15"/>\n</Page>\n)
st14, out14, put14 = run_case(LIVE_C14, XML_C14, [], { 'c1' => { 'legend' => { 'position' => 'right' } } })
el14 = elements_from_spec(put14.first || {})
check(st14.exitstatus == 0, "exits 0 (#{out14[-200..]})")
check(el14.find { |e| e['id'] == 'c1' }['legend'] == { 'position' => 'right' }, 'listed chart legend restored to the pre-C14 value')
check(el14.find { |e| e['id'] == 'c2' }['legend'] == { 'visibility' => 'hidden' }, 'unlisted chart keeps its hidden legend')

# ---------------------------------------------------------------------------
puts 'Case C16b - stale map title wrapper pruned and the map title restored'
LIVE_C16B = {
  'workbookId' => 'wb-test',
  'contents' => { 'schemaVersion' => 1, 'kind' => 'workbook', 'pages' => [{ 'id' => 'page-dash-1', 'name' => 'O' }],
                  'elements' => [
                    { 'id' => 'm1', 'kind' => 'region-map', 'name' => { 'visibility' => 'hidden', 'text' => 'Sales Map' } },
                    { 'id' => 'mapbox-m1', 'kind' => 'container' },
                    { 'id' => 'maptitle-m1', 'kind' => 'text', 'body' => '# Sales Map' }
                  ], 'layout' => '' }
}.freeze
XML_C16B = %(<Page type="grid" gridTemplateColumns="repeat(24, 1fr)" gridTemplateRows="auto" id="page-dash-1">\n<Element elementId="m1" gridColumn="1 / 25" gridRow="1 / 15"/>\n</Page>\n)
st16b, out16b, put16b = run_case(LIVE_C16B, XML_C16B, [])
el16b = elements_from_spec(put16b.first || {})
check(st16b.exitstatus == 0, "exits 0 (#{out16b[-200..]})")
check(el16b.none? { |e| %w[mapbox-m1 maptitle-m1].include?(e['id']) }, 'orphan wrapper container and heading text removed')
check(el16b.find { |e| e['id'] == 'm1' }['name'] == 'Sales Map', 'map title visible again (plain name restored)')

puts 'Case C15 - stale flush-tiles container pruned when the new layout no longer wraps'
LIVE_C15 = {
  'workbookId' => 'wb-test',
  'contents' => { 'schemaVersion' => 1, 'kind' => 'workbook', 'pages' => [{ 'id' => 'page-dash-1', 'name' => 'O' }],
                  'elements' => [
                    { 'id' => 'c1', 'kind' => 'bar-chart', 'name' => 'Sales' },
                    { 'id' => 'flush-page-dash-1', 'kind' => 'container', 'spacing' => 'small', 'elementGap' => 'hidden',
                      'style' => { 'padding' => 'none' } }
                  ], 'layout' => '' }
}.freeze
XML_C15 = %(<Page type="grid" gridTemplateColumns="repeat(24, 1fr)" gridTemplateRows="auto" id="page-dash-1">\n<Element elementId="c1" gridColumn="1 / 25" gridRow="1 / 15"/>\n</Page>\n)
st15, out15, put15 = run_case(LIVE_C15, XML_C15, [])
el15 = elements_from_spec(put15.first || {})
check(st15.exitstatus == 0, "exits 0 (#{out15[-200..]})")
check(el15.none? { |e| e['id'] == 'flush-page-dash-1' }, 'orphan flush-* container removed')

puts($fails.empty? ? "\nALL PASS" : "\n#{$fails.size} FAILED")
exit($fails.empty? ? 0 : 1)
