#!/usr/bin/env bash
# report-pbir-retail-performance — executable expectations (offline, creds-free).
# Run by corpus/run-corpus.sh --check after corpus_check.py passes.
#
# The synthetic "Retail Performance & Trends" report (exploded PBIR + TMSL model) through powerbi-to-sigma:
#   1. dm-resolver: the converter's output (golden/dm-converter-output.json: model.bim through the vendored
#      converter) is resolved with nothing nulled. A relationship-reached View column is exposed by Sigma as
#      "Col (REL)" ("Full Date (DATE_DIM)"); the resolver once indexed it by its bare name, nulled every ref
#      to it and blanked the prior-year / YTD summaries.
#   2. extract-pbir.py + build-workbook-from-pbir.rb (master-map.json = a live readback of the posted DM):
#      the one-dimension grouped tableEx keeps PBI's Total row (pivot-table + totals); the page-title +
#      subtitle textbox is the one header; charts carry Power BI's auto titles (objects.title is ignored).
#   3. the built spec passes the skill's preflight and spec lints.
# check_case.py asserts those properties; the resolved DM and the workbook spec are also pinned as goldens.
# Regenerate the goldens after an intended change with: bash checks.sh --update
set -uo pipefail
CASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$CASE_DIR/../../.." && pwd)"
SKILL="$REPO_ROOT/plugins/powerbi-to-sigma/skills/powerbi-to-sigma"
S="$SKILL/scripts"
G="$CASE_DIR/golden"
UPDATE="${1:-}"

command -v ruby >/dev/null || { echo "checks: ruby not found (required for the resolver and the builder)"; exit 1; }
command -v python3 >/dev/null || { echo "checks: python3 not found"; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
fail=0
# Goldens compare as parsed JSON, so a json-gem pretty-print difference never reads as drift.
pin() { # pin <fresh> <golden> <label>
  if [ "$UPDATE" = "--update" ]; then mkdir -p "$(dirname "$2")"; cp "$1" "$2"; echo "     updated $3"; return; fi
  if python3 - "$1" "$2" <<'PY'
import json, sys
a, b = (json.load(open(p, encoding="utf-8")) for p in sys.argv[1:3])
sys.exit(0 if a == b else 1)
PY
  then echo "     ok   $3"; else echo "     FAIL $3 differs from golden (bash checks.sh --update after an intended change)"; diff <(python3 -m json.tool "$2") <(python3 -m json.tool "$1") | head -30; fail=1; fi
}
run() { # run <label> <cmd...>
  if "${@:2}" >"$TMP/last.out" 2>&1; then :; else echo "     FAIL $1"; tail -20 "$TMP/last.out"; fail=1; fi
}

# the exploded PBIR parts live flattened here ("__" for "/"); rebuild the folder extract-pbir.py reads
mkdir -p "$TMP/pbir"
for f in "$CASE_DIR"/definition*; do
  rel="$(basename "$f")"; rel="${rel//__//}"
  mkdir -p "$TMP/pbir/$(dirname "$rel")"; cp "$f" "$TMP/pbir/$rel"
done

run "resolve_dm.rb" ruby "$CASE_DIR/resolve_dm.rb" "$SKILL" "$CASE_DIR/model.bim" "$G/dm-converter-output.json" "$TMP/dm-resolved.json" "$TMP/dm-resolver.json"
pin "$TMP/dm-resolved.json" "$G/dm-resolved.json" "resolved data model"

run "extract-pbir.py" python3 "$S/extract-pbir.py" --pbir-dir "$TMP/pbir" --out "$TMP/signals.json"
run "build-workbook-from-pbir.rb" ruby "$S/build-workbook-from-pbir.rb" --signals "$TMP/signals.json" --master-map "$CASE_DIR/master-map.json" \
  --data-model dm-fixture --name "Retail Performance & Trends" --source-title "Retail Performance & Trends" --model "$CASE_DIR/model.bim" \
  --control-scope-out "$TMP/control-scope.json" --coverage-out "$TMP/coverage.json" --masters-pruned-out "$TMP/masters-pruned.json" \
  --out "$TMP/workbook-spec.json" --layout-out "$TMP/layout.xml" --folder-id 00000000-0000-4000-8000-0000000f01d0
pin "$TMP/workbook-spec.json" "$G/workbook-spec.json" "workbook spec"

lint_fail=$fail
run "preflight lint" ruby "$S/lib/preflight_lint.rb" "$TMP/workbook-spec.json"
run "validate-spec (workbook)" ruby "$S/validate-spec.rb" --type workbook "$TMP/workbook-spec.json"
[ "$fail" -eq "$lint_fail" ] && echo "     ok   preflight and validate-spec are clean"

if [ -s "$TMP/dm-resolved.json" ] && [ -s "$TMP/workbook-spec.json" ]; then
  python3 "$CASE_DIR/check_case.py" "$TMP/dm-resolver.json" "$TMP/dm-resolved.json" "$TMP/workbook-spec.json" "$TMP/pbir" || fail=1
else
  echo "     FAIL check_case.py skipped: the resolver or builder produced no output"; fail=1
fi
exit "$fail"
