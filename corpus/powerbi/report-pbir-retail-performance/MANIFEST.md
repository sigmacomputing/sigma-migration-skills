# powerbi / report-pbir-retail-performance

A MODERN exploded **PBIR** report definition ("Retail Performance & Trends",
synthetic retail data, extracted 2026-06-07 from Fabric via `getDefinition`),
plus the paired TMSL model (`model.bim`) and the artifacts of a net-new migration
of it (2026-12-14): the converter's output, a master-map from the posted data
model's readback, and the workbook the builder produced.
Flattened here with `__` standing in for `/` in the original Fabric part paths
(e.g. `definition__pages__page1__visuals__d3c0000000000000__visual.json` =
`definition/pages/page1/visuals/d3c0000000000000/visual.json`).

`definition.pbir`'s `semanticmodelid` is sanitized to zeros; `model.bim` names a
placeholder account/database/schema (`demo-account`, `DEMO_DB.DEMO`).

## Features exercised

- PBIR multi-part layout: `definition__report.json`, `pages.json`, per-visual `visual.json`
- 10 visuals on one page: a header textbox (`hdrbanner0001`: the page name on its
  first line, a subtitle on its second), 4 KPI cards `d3c...`, 4 charts `d3ch...`,
  1 table `d3tb...`. The charts and the table also carry `objects.title` text, which
  Power BI never renders (a visual's title is `visualContainerObjects.title`).
- Bookmarks (`bookmarks.json` + 3 `.bookmark.json` states — the
  bookmark→per-state-Sigma-workbook migration input)
- A star model where the report reads relationship-reached columns: the converter's
  "ORDER_FACT View" exposes them as `Full Date (DATE_DIM)`, and two summary elements
  ("Net Revenue PY", "Net Revenue YTD") build `DateTrunc(...)` over that label.

## Converter and checks

`checks.sh` (offline, creds-free; `bash checks.sh --update` regenerates the goldens):

1. `resolve_dm.rb` runs the skill's dm-resolver over `golden/dm-converter-output.json`
   (the vendored converter's output for `model.bim` with the placeholder connection
   `00000000-0000-4000-8000-00000000c0de`, `DEMO_DB`, `DEMO`) and pins `golden/dm-resolved.json`.
2. `extract-pbir.py` + `build-workbook-from-pbir.rb` (with `master-map.json`, the data model's
   readback; `data_model` is the placeholder `dm-fixture`) build `golden/workbook-spec.json`,
   which must pass `preflight_lint.rb` and `validate-spec.rb`.
3. `check_case.py` asserts the regressions this case pins:
   - **resolver label model** — nothing is nulled; the summaries keep
     `DateTrunc(..., [ORDER_FACT View/Full Date (DATE_DIM)])`;
   - **tableEx Total row** — the one-dimension grouped Region table is a one-level
     `pivot-table` with `totals`;
   - **one page title** — one header text (title + subtitle) inside one header band;
   - **chart titles** — Power BI's auto titles ("Net Revenue $ by Category"), never `objects.title`.

To regenerate `golden/dm-converter-output.json` after a converter bump, run the skill's
`migrate-powerbi.rb --tmsl model.bim --pbir <bundle of the definition__ parts> --connection
00000000-0000-4000-8000-00000000c0de --database DEMO_DB --schema DEMO --stop-before-post --no-reuse`
and keep `conv-meta.json` from its work directory.

## Expectations

```json
{
  "artifacts": [
    {"path": "checks.sh", "format": "text"},
    {"path": "check_case.py", "format": "text"},
    {"path": "resolve_dm.rb", "format": "text"},
    {"path": "model.bim", "format": "json"},
    {"path": "master-map.json", "format": "json"},
    {"path": "definition.pbir", "format": "json"},
    {"path": "definition__report.json", "format": "json"},
    {"path": "definition__version.json", "format": "json"},
    {"path": "definition__pages__pages.json", "format": "json"},
    {"path": "definition__pages__page1__page.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__hdrbanner0001__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3c0000000000000__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3c0000000000001__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3c0000000000002__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3c0000000000003__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3ch0000000001__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3ch0000000002__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3ch0000000003__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3ch0000000004__visual.json", "format": "json"},
    {"path": "definition__pages__page1__visuals__d3tb0000000001__visual.json", "format": "json"},
    {"path": "definition__bookmarks__bookmarks.json", "format": "json"},
    {"path": "definition__bookmarks__overview.bookmark.json", "format": "json"},
    {"path": "definition__bookmarks__kpisOnly.bookmark.json", "format": "json"},
    {"path": "definition__bookmarks__trendSpotlight.bookmark.json", "format": "json"}
  ],
  "goldens": {
    "dm-converter-output.json": {
      "elements": 8,
      "columns": 62,
      "metrics": 7,
      "relationships": 4,
      "warnings": 7,
      "element_names": ["ORDER_FACT", "CUSTOMER_DIM", "PRODUCT_DIM", "DATE_DIM", "PROMO_DIM", "ORDER_FACT View", "Net Revenue PY", "Net Revenue YTD"]
    },
    "dm-resolved.json": {
      "elements": 8,
      "columns": 62,
      "metrics": 7,
      "relationships": 4,
      "element_names": ["ORDER_FACT", "CUSTOMER_DIM", "PRODUCT_DIM", "DATE_DIM", "PROMO_DIM", "ORDER_FACT View", "Net Revenue PY", "Net Revenue YTD"]
    },
    "workbook-spec.json": {"pages": 2, "elements": 13, "columns": 49}
  }
}
```
