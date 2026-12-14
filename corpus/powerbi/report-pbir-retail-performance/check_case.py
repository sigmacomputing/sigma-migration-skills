#!/usr/bin/env python3
"""Expectations for corpus case powerbi/report-pbir-retail-performance (offline, creds-free).

Pins the three regressions that a net-new migration of this report hit, plus the title fix:

  1  dm-resolver label model   a relationship-reached View column is exposed as "Col (REL)"; the converter's
                               refs to it must survive the resolver (they were nulled, which blanked the
                               prior-year / YTD summaries)
  2  tableEx Total row         a one-dimension grouped tableEx with totals on is a one-level pivot-table with
                               PBI's Total row
  3  one page title            a "<page name>\\n<subtitle>" textbox is THE header (subtitle carried): the title
                               appears once, not as a generated banner plus the textbox
  4  chart titles              named like Power BI shows them (container title or auto title), never from
                               objects.title

usage: check_case.py <resolver-log.json> <resolved-dm.json> <workbook-spec.json> <pbir-dir>
"""
import glob
import json
import os
import re
import sys

log_path, dm_path, wb_path, pbir_dir = sys.argv[1:5]
fails = []


def check(cond, msg):
    print("     %s %s" % ("ok  " if cond else "FAIL", msg))
    if not cond:
        fails.append(msg)


log = json.load(open(log_path, encoding="utf-8"))
dm = json.load(open(dm_path, encoding="utf-8"))
wb = json.load(open(wb_path, encoding="utf-8"))
doc = wb["document"]
elements = {e["id"]: e for e in doc["elements"]}

# ---- 1 the resolver keeps the converter's refs to relationship-labelled View columns ----
dm_els = {e["name"]: e for p in dm["pages"] for e in p["elements"]}
check(log["summary"]["nulled"] == 0 and not log["nulled"],
      "1 dm-resolver nulls nothing (nulled: %s)" % [(n["element"], n["name"], n.get("unresolved_refs")) for n in log["nulled"]])
view = dm_els.get("ORDER_FACT View")
joined = [c["formula"] for c in (view or {}).get("columns", []) if c["formula"].count("/") == 2 and c["formula"].startswith("[ORDER_FACT/DATE_DIM/")]
check(bool(joined), "1 the View carries relationship-reached DATE_DIM columns (%d)" % len(joined))
for name, col in (("Net Revenue PY", "Year"), ("Net Revenue YTD", "Year"), ("Net Revenue YTD", "Month")):
    c = next((c for c in dm_els.get(name, {}).get("columns", []) if c.get("name") == col), None)
    f = (c or {}).get("formula", "")
    check(c is not None and f.startswith("DateTrunc(") and "[ORDER_FACT View/Full Date (DATE_DIM)]" in f,
          "1 %s / %s keeps DateTrunc over 'Full Date (DATE_DIM)' (formula: %s)" % (name, col, f))
check(any("DateLookback" in (c.get("formula") or "") for c in dm_els.get("Net Revenue PY", {}).get("columns", [])),
      "1 the prior-year column still reads the Year column it was nulled out of")

# ---- 2 the one-dimension grouped tableEx keeps PBI's Total row ----
pivots = [e for e in doc["elements"] if e.get("kind") == "pivot-table"]
check(len(pivots) == 1, "2 exactly one pivot-table: the Region table (got %d)" % len(pivots))
if pivots:
    p = pivots[0]
    check(p.get("totals", {}).get("showGrandTotals") == "shown" and p["totals"].get("totalPosition") == "last",
          "2 it carries the Total row (totals: %s)" % p.get("totals"))
    check(len(p.get("rowsBy", [])) == 1 and "groupings" not in p, "2 one row level, no leftover groupings (rowsBy %s)" % p.get("rowsBy"))
    check(len(p.get("values", [])) == 5, "2 the five measures are its values (%d)" % len(p.get("values", [])))
    row_col = next((c for c in p["columns"] if c["id"] == p["rowsBy"][0]["columnId"]), {})
    check(row_col.get("name") == "Region", "2 it rows by Region (got %r)" % row_col.get("name"))

# ---- 3 the page title appears once, with its subtitle ----
texts = [e for e in doc["elements"] if e.get("kind") == "text"]
check(len(texts) == 1, "3 exactly one text element on the page: the header (got %d)" % len(texts))
if texts:
    body = texts[0]["body"]
    check(body.startswith("# ") and ">Retail Performance & Trends</span>" in body and body.count("Retail Performance & Trends") == 1,
          "3 its heading is the page title, once")
    check("Net revenue, profitability, and order mix" in body, "3 and it carries the subtitle")
    layout = doc["layout"] if isinstance(doc.get("layout"), str) else ""
    bands = re.findall(r'<Container elementId="(band-[^"]*-hdr)"', layout)
    check(len(bands) == 1, "3 one header band container in the layout (got %s)" % bands)
    check(bool(bands) and re.search(r'<Container elementId="%s".*?<Element elementId="%s"' % (re.escape(bands[0]), re.escape(texts[0]["id"])), layout, re.S) is not None,
          "3 the header text sits inside that band")

# ---- 4 chart names are what Power BI shows, never objects.title ----
objects_titles = set()
for f in glob.glob(os.path.join(pbir_dir, "definition", "pages", "*", "visuals", "*", "visual.json")):
    v = json.load(open(f, encoding="utf-8"))["visual"]
    for item in v.get("objects", {}).get("title", []):
        t = item.get("properties", {}).get("text", {}).get("expr", {}).get("Literal", {}).get("Value")
        if t:
            objects_titles.add(t.strip("'"))
check(len(objects_titles) >= 4, "4 the PBIR carries objects.title text that Power BI never renders (%d)" % len(objects_titles))
chart_kinds = ("bar-chart", "line-chart", "donut-chart", "pie-chart", "area-chart", "combo-chart")
names = [e.get("name") for e in doc["elements"] if e.get("kind") in chart_kinds]
check(not (objects_titles & set(names)), "4 no chart is named from objects.title (%s)" % sorted(objects_titles & set(names)))
chart_names = sorted(e["name"] for e in doc["elements"] if e.get("kind") in ("bar-chart", "line-chart", "donut-chart"))
want = ["Net Revenue $ and Net Revenue PY by Year", "Net Revenue $ by Category", "Net Revenue $ by Month Number", "Net Revenue $ by Promo Type"]
check(chart_names == sorted(want), "4 charts carry Power BI's auto titles (got %s)" % chart_names)

sys.exit(1 if fails else 0)
