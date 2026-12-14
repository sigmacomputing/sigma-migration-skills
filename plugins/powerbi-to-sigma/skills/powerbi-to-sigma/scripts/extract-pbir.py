#!/usr/bin/env python3
"""extract-pbir.py — pull a Power BI report's PBIR and emit a normalized signals.json.

The PBI analog of tableau-to-sigma's parse-twb-layout.rb. Given a PBIR report
folder (already on disk from a Fabric getDefinition, e.g. /tmp/pbir) OR a live
(workspaceId, reportId) to fetch, it walks the report definition and emits one
normalized record per visual: chart kind, the field bindings per role
(x / y / color / value / rows / columns), and canvas position (x,y,w,h) plus the
page geometry. That normalized signals.json is the single input to
build-workbook-from-pbir.rb.

PBIR (Power BI Enhanced Report) on-disk shape (see research/powerbi-visual-layout.md §2c):
    <Report>.Report/definition/
      pages/pages.json                  -> pageOrder, activePageName
      pages/<pg>/page.json              -> displayName, width, height
      pages/<pg>/visuals/<id>/visual.json -> position{x,y,z,width,height}, visual.visualType, visual.query.queryState

Field bindings live under visual.query.queryState.<Role>.projections[].queryRef
(e.g. "EMPLOYEES.Total Salary"); Role is Category/Y/Values/Rows/Columns/Series/etc.

Usage:
    # from an already-extracted PBIR folder (no network):
    python3 scripts/extract-pbir.py --pbir-dir /tmp/pbir --out /tmp/pbir/signals.json

    # fetch a live report first (device-code, cached token), then extract:
    python3 scripts/extract-pbir.py --workspace <wsId> --report <reportId> \
        --pbir-dir /tmp/pbir --out /tmp/pbir/signals.json

Idempotent: re-running overwrites signals.json; a fetch only re-downloads when
--workspace/--report are given (otherwise it parses whatever is on disk).
"""
import argparse, base64, json, os, re, sys, time
import importlib.util

CLIENT_ID = "ea0616ba-638b-4df5-95b9-636659ae5121"  # Power BI Desktop public client
_TENANT   = os.environ.get("PBI_TENANT", "organizations")  # #347: guest/B2B tenant via PBI_TENANT
AUTHORITY = f"https://login.microsoftonline.com/{_TENANT}"
SCOPES    = ["https://api.fabric.microsoft.com/.default"]
CACHE     = os.environ.get("PBI_TOKEN_CACHE") or ("/tmp/pbiauth/cache.bin" if _TENANT == "organizations" else f"/tmp/pbiauth/cache-{_TENANT}.bin")
FAB_BASE  = "https://api.fabric.microsoft.com/v1"

# PBIR visualType -> Sigma element kind (research/powerbi-visual-layout.md §4e).
# visualType -> Sigma kind + ROLE CLASS resolves through the catalogs
# (refs/catalogs/viz-kind.json + custom-visual.json) via lib/pbi_viz_kind.py — the
# SAME files the Ruby builder and extract-report-classic.py read, so the three can
# not drift. Replaces the hand-maintained VISUAL_KIND dict whose
# `.get(vtype, "bar")` default silently coerced any unrecognized visual into a bar
# chart (measured on 4 real customer .pbix files: 21 third-party date-picker
# slicers became bar charts, so nearly every page lost its date filter).


def _load_pbi_viz_kind():
    """Import lib/pbi_viz_kind.py by path (no sys.path mutation)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "pbi_viz_kind.py")
    spec = importlib.util.spec_from_file_location("pbi_viz_kind", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_vk = _load_pbi_viz_kind()
_VK = _vk.load(_vk.default_catalog_dir(__file__))

# PBI bar families: *Bar* visuals render HORIZONTALLY; *Column* visuals render
# vertically (Sigma's default). Sigma's bar-chart `orientation` field accepts
# ONLY "horizontal" — vertical is expressed by omitting the field; sending
# "vertical" is rejected (invalid_request). Verified via a workbook PUT
# round-trip 2026-06-02.
HBAR_TYPES = {"barChart", "clusteredBarChart", "stackedBarChart",
              "hundredPercentStackedBarChart"}

# Stacking: PBI clustered -> Sigma "none" (side-by-side), stacked -> "stacked",
# 100% -> "normalized". The Sigma `stacking` enum is none|stacked|normalized
# (OpenAPI BarChart.stacking; "normalized" = "stack scaled to 100%"). "100" is
# NOT valid — the API rejects it as "Invalid value: string" ([bead]).
# IMPORTANT: emit "none" explicitly — a multi-series Sigma bar defaults to
# STACKED, so a clustered PBI chart comes out stacked otherwise.
STACKED_TYPES = {"stackedBarChart", "stackedColumnChart", "stackedAreaChart",
                 "hundredPercentStackedBarChart", "hundredPercentStackedColumnChart"}
PCT_STACKED_TYPES = {"hundredPercentStackedBarChart", "hundredPercentStackedColumnChart"}

def _stacking(vtype):
    if vtype in PCT_STACKED_TYPES: return "normalized"
    if vtype in STACKED_TYPES: return "stacked"
    return "none"


def _fetch_pbir(ws, report, out_dir):
    """Download a report's PBIR parts into out_dir via Fabric getDefinition.

    Fast discovery: LRO polling is 0.5s-first + backoff (pbi_fabric.lro) instead
    of sleeping the full Retry-After before the first status check; a per-task
    timings.json lands next to the parts."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import pbi_fabric as fab  # injects truststore (corp TLS inspection — mandatory)
    tm = fab.Timings()
    tok = tm.timed("auth", lambda: fab.get_token())
    if not tok:
        sys.exit("AUTH FAIL — no token")
    try:
        defn = tm.timed("report-def", lambda: fab.fetch_definition(
            tok, ws, "reports", report, None, label="report getDefinition"))
    except RuntimeError as e:
        sys.exit(str(e))
    fab.write_parts(defn, out_dir, flatten=False)
    t = tm.write(os.path.join(out_dir, "timings.json"), status="ok", report=report)
    print(f"[extract-pbir] fetched PBIR -> {out_dir} "
          f"({t['totalSeconds']}s: " + "  ".join(f"{x['task']}={x['seconds']}s" for x in t["tasks"]) + ")",
          file=sys.stderr)


def _hierarchy_level_ref(expr):
    """Table.Level for a user-defined hierarchy level (its queryRef,
    Table.Hierarchy.Level, names no column). None for anything else, including
    date-hierarchy variations (PropertyVariationSource), which keep their queryRef."""
    level = (expr or {}).get("HierarchyLevel") if isinstance(expr, dict) else None
    if not isinstance(level, dict) or not level.get("Level"):
        return None
    hierarchy = (level.get("Expression") or {}).get("Hierarchy") or {}
    entity = ((hierarchy.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
    return f"{entity}.{level['Level']}" if entity else None


def _field_ref(field):
    """Canonical `Entity.Property` (or `Fn(Entity.Property)`) from a PBIR field
    expression, or None when the shape is not modelled exactly. The field
    expression is the source of truth: a projection's `queryRef` is a cached
    display string that goes STALE when a measure/column is renamed in the model
    (G22), so binding by it makes a live field look "missing". Unknown aggregation
    function codes and Entity-less (alias-only) refs return None so the caller
    falls back to the queryRef instead of guessing."""
    if not isinstance(field, dict):
        return None
    for kind in ("Measure", "Column"):
        node = field.get(kind)
        if isinstance(node, dict):
            ent = ((node.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
            prop = node.get("Property")
            return f"{ent}.{prop}" if ent and prop else None
    agg = field.get("Aggregation")
    if isinstance(agg, dict) and agg.get("Function") in AGG_FUNC:
        inner = _field_ref(agg.get("Expression"))
        return f"{AGG_FUNC[agg['Function']]}({inner})" if inner else None
    return None


_QREF_FN = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]*)\(")


def _agg_queryref_fn(p):
    """Aggregate function name Power BI wrote into the projection's queryRef
    ("Min(T.c)" -> "Min"), or None. The name is authoritative over the numeric code."""
    m = _QREF_FN.match(p.get("queryRef") or "")
    return m.group(1) if m else None


def _projection_ref(p):
    field = p.get("field")
    agg = field.get("Aggregation") if isinstance(field, dict) else None
    if isinstance(agg, dict):
        fn = _agg_queryref_fn(p)
        inner = _field_ref(agg.get("Expression")) if fn else None
        if fn and inner:
            return f"{fn}({inner})"
    # A table visual's implicit (default-summarization) aggregate is written ONLY
    # into the queryRef ("Sum(T.c)"); the field is a bare Column. Keep the
    # aggregate, with the field-bound column (the queryRef's inner name can be stale).
    if isinstance(field, dict) and isinstance(field.get("Column"), dict):
        fn = _agg_queryref_fn(p)
        col = _field_ref(field)
        if fn and col:
            return f"{fn}({col})"
    return (_hierarchy_level_ref(p.get("field")) or _field_ref(p.get("field"))
            or p.get("queryRef") or p.get("nativeQueryRef"))


def _binding_aliases(query_state):
    """{field-derived ref: stale/alternate queryRef} for every projection whose
    cached queryRef differs from the ref we bind by (G22). Lets a consumer still
    resolve a name that older artifacts (master-map, notes) recorded."""
    out = {}
    for blk in (query_state or {}).values():
        for p in (blk or {}).get("projections", []):
            if not isinstance(p, dict):
                continue
            ref, qr = _projection_ref(p), p.get("queryRef")
            if ref and qr and ref != qr:
                out[ref] = qr
    return out


_MATRIX_TYPES = ("pivotTable", "matrix")
_MATRIX_LEVEL_ROLES = ("Rows", "Columns")
# Power BI's date hierarchy (auto date/time variation or Year/Quarter/Month/Week/Day
# levels). Stricter than _drill_signal's test: a user hierarchy ("Geo Hierarchy.Country")
# is NOT a date hierarchy.
_DATE_LEVEL_RE = re.compile(
    r"((?:^|\.)date\.variation\.|(?:^|\.)date hierarchy(?:\.|$)|(?:^|\.)(?:year|quarter|month|week|day|date)$)", re.I)
# User calendar hierarchies ("Calendar.Fiscal.Fiscal Month", "Time.Time Hierarchy.Yr",
# "Orders.ORDER_YEAR"). Every identifier (table, hierarchy, leaf) is split into lowercase
# WORDS (spaces, underscores, hyphens, dots, camelCase and digit boundaries), then matched as
# whole words, so ORDER_YEAR / OrderYear count but 'Candidates' / 'Status Updates' do not.
#  - a leaf is a date grain when one of its words is a grain word, unless it is clearly a
#    measure-like bucket ("Days Overdue Bucket", "Aging Band", "Months Since Signup");
#  - a table/hierarchy is date-scoped by the words date / calendar. Neither 'time' (a
#    timesheet's Client > Project > Task) nor 'fiscal' (a 'Fiscal Actuals' account tree) is
#    scope; 'fiscal' and 'period' count only as LEAF grain words (FISCAL_YEAR, FISCAL_PERIOD).
#  - under a date-scoped table/hierarchy a leaf may also be a compact grain (Y, Q, M, D,
#    FQ, FM); outside that scope a one-letter leaf is not a grain;
#  - the auto-date markers are anchored (a 'Date.Variation.' segment pair, a whole 'Date
#    Hierarchy' segment), so 'Candidate Hierarchy', a 'Product Variations' table or a
#    'Product.Variation.Color' hierarchy is not a date hierarchy.
# A role is a date hierarchy only with at least two levels that each carry a grain word, and
# at least two DISTINCT grain words between them (_is_date_hierarchy): Year + Month is a
# drill, while Order Date + Ship Date (one grain, 'date') or Fiscal Year + Holiday (Holiday
# has no grain) are independent columns and stay bound.
_DATE_GRAIN_WORDS = frozenset((
    "year", "years", "yr", "fy", "quarter", "qtr", "month", "months", "mth", "mo",
    "week", "wk", "day", "days", "date", "period", "periods", "fiscal"))
_DATE_SCOPED_GRAIN_WORDS = frozenset(("y", "q", "m", "d", "fq", "fm"))
_DATE_BUCKET_WORDS = frozenset((
    "overdue", "since", "bucket", "buckets", "band", "bands", "aging", "ageing", "age", "ages"))
_DATE_SCOPE_WORDS = frozenset(("date", "calendar"))


def _words(name):
    s = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])",
               " ", str(name))
    return [w for w in re.split(r"[^A-Za-z0-9]+", s.lower()) if w]


def _date_grains(ref):
    parts = str(ref).split(".")
    leaf = set(_words(parts[-1]))
    if leaf & _DATE_BUCKET_WORDS:
        return set()
    grains = leaf & _DATE_GRAIN_WORDS
    if any(set(_words(p)) & _DATE_SCOPE_WORDS for p in parts[:-1]):
        grains |= leaf & _DATE_SCOPED_GRAIN_WORDS
    return grains


def _is_date_ref(ref):
    ref = str(ref)
    if _DATE_LEVEL_RE.search(ref):
        return True
    parts = ref.split(".")
    if _date_grains(ref):
        return True
    return any(set(_words(p)) & _DATE_SCOPE_WORDS for p in parts[:-1])


def _is_date_hierarchy(projs):
    raw = [p.get("queryRef") or p.get("nativeQueryRef") for p in projs]
    raw = [r for r in raw if r]
    date_refs = [r for r in raw if _is_date_ref(r)]
    grain_sets = [g for g in (_date_grains(r) for r in date_refs) if g]
    grains = set().union(*grain_sets)
    # Distinct grains distinguish Year/Month drills from independent date columns.
    return len(grain_sets) >= 2 and len(grains) >= 2


def _matrix_levels(query_state, visual_type):
    """{Role: {levels, active, date}} for a matrix's multi-level Rows/Columns roles.

    `levels` is every projection in order, `active` the level(s) Power BI opens at;
    `date` marks a date hierarchy (only the active level is bound, see _role_bindings).
    None when there is nothing multi-level (non-matrix, or single-level roles)."""
    if visual_type not in _MATRIX_TYPES:
        return None
    out = {}
    for role in _MATRIX_LEVEL_ROLES:
        projs = [p for p in ((query_state or {}).get(role) or {}).get("projections", [])
                 if isinstance(p, dict)]
        levels = [r for r in (_projection_ref(p) for p in projs) if r]
        if len(levels) < 2:
            continue
        active = [r for r in (_projection_ref(p) for p in projs if p.get("active") is True) if r]
        out[role] = {"levels": levels, "active": active, "date": _is_date_hierarchy(projs)}
    return out or None


def _role_bindings(query_state, visual_type=None):
    """{Role: [queryRef, ...]} from visual.query.queryState.

    bead hjke(c): a date-hierarchy role carries one projection PER LEVEL
    (Year/Quarter/Month/Day); the drilled-to level is flagged `active`. When any
    projection in a role carries an active flag, keep only the active one(s) so a
    day-drilled line binds Day instead of collapsing to the first level (Year).

    Matrices (pivotTable/matrix) are exempt for Rows and Columns: the active flag
    there only records which level Power BI opens collapsed, and the +/- buttons
    reveal the rest, so every level is kept in order. A DATE hierarchy is not exempt
    (every date level would open the Sigma pivot at Day grain), so it keeps the
    active level(s) only.
    """
    out = {}
    for role, blk in (query_state or {}).items():
        projs = [p for p in blk.get("projections", []) if isinstance(p, dict)]
        active = [p for p in projs if p.get("active") is True]
        if (visual_type in _MATRIX_TYPES and role in _MATRIX_LEVEL_ROLES
                and active and len(active) < len(projs) and not _is_date_hierarchy(projs)):
            print(f"[extract-pbir] matrix: role {role} keeps all {len(projs)} level(s) "
                  f"({len(active)} active); Power BI opens it collapsed", file=sys.stderr)
        elif active and len(active) < len(projs):
            print(f"[extract-pbir] drill: role {role} has {len(projs)} hierarchy level(s); "
                  f"using active level only", file=sys.stderr)
            projs = active
        refs = [_projection_ref(p) for p in projs]
        out[role] = [r for r in refs if r]
    # Azure Maps uses cartesian-looking role names for geographic coordinates.
    # Canonicalize the roles, never the bound column names; scatter X/Y must stay
    # untouched. Remove the raw keys so Y cannot later be mistaken for bubble size.
    if visual_type == "azureMap":
        for source, target in (("X", "Longitude"), ("Y", "Latitude")):
            raw = out.pop(source, [])
            if raw:
                out[target] = list(dict.fromkeys((out.get(target) or []) + raw))
    return out


def _drill_signal(query_state):
    """Preserve a chart hierarchy when PBIR proves one exists.

    The normal bindings keep only the active projection so the chart initially
    renders at Power BI's saved drill level.  A Sigma drill control needs the
    complete ordered hierarchy as well, so carry it separately.  Multiple
    measures in one role are not a hierarchy: require either an explicit
    projection ``active`` marker or date/hierarchy-shaped level names.
    """
    for role, blk in (query_state or {}).items():
        projs = [p for p in (blk or {}).get("projections", []) if isinstance(p, dict)]
        raw = [p.get("queryRef") or p.get("nativeQueryRef") for p in projs]
        levels = [_projection_ref(p) for p in projs]
        levels = [r for r in levels if r]
        if len(levels) < 2:
            continue
        active = [_projection_ref(p) for p in projs if p.get("active") is True]
        active = [r for r in active if r]
        # judged on the raw queryRefs: a hierarchy level's names its hierarchy
        hierarchy_named = all(
            re.search(r"(variation|hierarchy|(?:^|\.)(?:year|quarter|month|week|day|date)$)",
                      str(ref), re.I)
            for ref in raw if ref
        )
        if not active and not hierarchy_named:
            continue
        return {
            "role": role,
            "levels": levels,
            "active": active[0] if active else levels[0],
        }
    return None


def _obj_flag(visual, key):
    """objects.<key>[0].properties.show.expr.Literal.Value -> True/False/None.

    bead n9u9 (labels) / ry0n (legend): PBI stores per-visual toggles as string
    literals 'true'/'false'; absent means tool default -> None (callers keep
    their back-compat behavior on None)."""
    for item in visual.get("objects", {}).get(key, []):
        v = item.get("properties", {}).get("show", {}).get("expr", {}).get("Literal", {}).get("Value")
        if v is not None:
            return str(v).strip("'").lower() == "true"
    return None


def _textbox_body(visual):
    """Best-effort text body for textbox/card-title visuals."""
    objs = visual.get("objects", {})
    for key in ("general", "text"):
        for item in objs.get(key, []):
            props = item.get("properties", {})
            t = props.get("text", {}).get("expr", {}).get("Literal", {}).get("Value")
            if t:
                return t.strip("'")
            # Modern PBIR textboxes store rich text as paragraphs[].textRuns[]
            # instead of a scalar properties.text literal. Preserve paragraph
            # boundaries so the builder can promote a title + subtitle together.
            lines = []
            for paragraph in props.get("paragraphs", []):
                line = "".join(
                    run.get("value", "")
                    for run in paragraph.get("textRuns", [])
                    if isinstance(run, dict)
                ).strip()
                if line:
                    lines.append(line)
            if lines:
                return "\n".join(lines)
    return None


def _visual_title(visual):
    """The PBI visual's title text: visualContainerObjects.title[].properties.text.expr.Literal.Value.
    Power BI renders ONLY the container title; `objects.title` is not a property a visual has, so
    it is ignored (reading it showed text Power BI never displays). Returns None when the title is
    hidden, unset or auto (no text), so the builder derives PBI's auto title ("<measure> by <field>")."""
    titles = visual.get("visualContainerObjects", {}).get("title") or []
    for item in titles:
        props = item.get("properties", {})
        # respect an explicit show:false
        show = props.get("show", {}).get("expr", {}).get("Literal", {}).get("Value")
        t = props.get("text", {}).get("expr", {}).get("Literal", {}).get("Value")
        if show == "false":
            return None
        if t:
            return t.strip("'")
    return None


# bead f972: PBI aggregation function codes (query OrderBy / sortDefinition
# Aggregation.Function) -> the function name PBI uses in aggregated queryRefs
# ("Sum(ABSENCE_RECORDS.HOURS)").
# Follows Power BI's QueryAggregateFunction enum (verified against real PBIR: 3 pairs with
# queryRef "Min(...)", 4 with "Max(...)"). Only a fallback: _projection_ref prefers the
# function name in the projection's queryRef.
AGG_FUNC = {0: "Sum", 1: "Avg", 2: "Count", 3: "Min", 4: "Max", 5: "CountNonNull",
            6: "Median", 7: "StandardDeviation", 8: "Variance"}


def _expr_queryref(expr):
    """Best-effort queryRef string from a PBI field expression (Measure/Column/
    Aggregation shapes). Returns None for shapes we don't model (hierarchies)."""
    if not isinstance(expr, dict):
        return None
    level = _hierarchy_level_ref(expr)
    if level:
        return level
    strict = _field_ref(expr)
    if strict:
        return strict
    if "Aggregation" in expr:
        inner = _expr_queryref(expr["Aggregation"].get("Expression"))
        fn = AGG_FUNC.get(expr["Aggregation"].get("Function"), "Sum")
        return f"{fn}({inner})" if inner else None
    for k in ("Measure", "Column"):
        if k in expr:
            ent = (expr[k].get("Expression") or {}).get("SourceRef", {}).get("Entity")
            prop = expr[k].get("Property")
            if prop:
                return f"{ent}.{prop}" if ent else prop
    return None


def _sort_signal(visual):
    """bead f972: visual.query.sortDefinition.sort[0] -> {queryRef, direction}.

    PBIR carries the visual's sort as query.sortDefinition.sort[]: each entry is
    {field: <field expr>, direction: "Ascending"|"Descending"}. Resolve the sorted
    field back to a bound projection's queryRef (exact field-expression match
    first — projections carry the same `field` object — then a derived
    Entity.Property fallback) so the builder can map it to a Sigma column id."""
    sd = (visual.get("query") or {}).get("sortDefinition") or {}
    entries = sd.get("sort") or []
    qs = (visual.get("query") or {}).get("queryState") or {}
    if not entries:
        # No EXPLICIT sort persisted. Do NOT leave a table/matrix unsorted — Power BI
        # still applies a default: a table/matrix sorts by its FIRST column ascending.
        # Reproduce that so the migrated pivot matches the report; otherwise Sigma
        # applies its own (different) default and the row order silently diverges.
        # (Charts are excluded — their categorical/axis order is handled elsewhere.)
        # Caveat recorded downstream: the parity/executeQueries ROW ORDER is the DAX
        # ORDER BY, NOT this visual sort — never infer the sort from parity output.
        if str(visual.get("visualType", "")) in ("tableEx", "pivotTable", "matrix"):
            for role in ("Rows", "Category", "Values"):  # first non-empty = leftmost column
                for p in (qs.get(role) or {}).get("projections", []):
                    if isinstance(p, dict):
                        qr = _projection_ref(p)
                        if qr:
                            return {"queryRef": qr, "direction": "asc", "default": True}
        return None
    first = entries[0]
    direction = "desc" if str(first.get("direction", "")).lower().startswith("desc") else "asc"
    fld = first.get("field")
    for _role, blk in qs.items():
        for p in blk.get("projections", []):
            if isinstance(p, dict) and p.get("field") == fld:
                qr = _projection_ref(p)
                if qr:
                    return {"queryRef": qr, "direction": direction}
    qr = _expr_queryref(fld)
    return {"queryRef": qr, "direction": direction} if qr else None


def _proj_format(proj):
    """Best-effort numeric format carried on a projection (PBIR rarely inlines it,
    but newer exports may). Returns a Sigma-ish format hint string or None."""
    fmt = proj.get("format") or proj.get("formatString")
    return fmt if isinstance(fmt, str) and fmt else None


def _literal(prop):
    """Unwrap a PBI property's literal value: {expr:{Literal:{Value:"'x'"}}} -> "x".
    Numeric literals come through as "400D"/"0.45L" — strip the type suffix."""
    if not isinstance(prop, dict):
        return None
    v = (prop.get("expr") or {}).get("Literal", {}).get("Value")
    if v is None:
        return None
    s = str(v).strip()
    if s.startswith("'") and s.endswith("'"):
        return s[1:-1]
    # numeric literal with a trailing type tag (D=double, L=long, M=decimal)
    m = __import__("re").fullmatch(r"(-?\d+(?:\.\d+)?)[DLMF]?", s)
    return m.group(1) if m else s


def _color_literal(prop):
    """A PBI color property is either a flat literal ('#RRGGBB') or a themed
    solid color {solid:{color:{expr:{Literal:{Value:"'#...'"}}}}}. Return the hex
    string or None."""
    if not isinstance(prop, dict):
        return None
    direct = _literal(prop)
    if direct and str(direct).startswith("#"):
        return direct
    solid = (prop.get("solid") or {}).get("color")
    return _color_literal(solid) if solid else None


def _background_style(owner):
    """Power BI visual/page background -> released Sigma style fields.

    PBIR has used both `background` and `general` object buckets. Preserve a
    visible solid fill and map 100% transparency to Sigma's transparent token;
    dynamic/theme expressions without a literal remain unset rather than being
    guessed.
    """
    objects = (owner or {}).get("objects", {}) or {}
    for key in ("background", "general"):
        for item in objects.get(key, []) or []:
            props = (item or {}).get("properties", {}) or {}
            show = _literal(props.get("show", {}))
            if str(show).lower() == "false":
                continue
            color = (_color_literal(props.get("color", {})) or
                     _color_literal(props.get("fill", {})) or
                     _color_literal(props.get("background", {})))
            transparency = _literal(props.get("transparency", {}))
            if transparency is not None:
                try:
                    if float(transparency) >= 100:
                        color = "transparent"
                except (TypeError, ValueError):
                    pass
            if color:
                return {"backgroundColor": color}
    return None


# bead (A) reference lines: PBI analytics-pane lines live in the visual's
# `objects` under axis-scoped keys. Each is a list of instances; each instance's
# `properties` carries {value, displayName, lineColor, show, ...}. A `value`
# literal -> a constant Sigma refMark; a measure-bound line (no flat value) is
# flagged via expr (the builder formula-wraps it). axis maps to Sigma's
# refMarks.axis: y-axis lines -> 'series', x-axis lines -> 'axis'.
REFLINE_OBJECT_AXIS = {
    "y1AxisReferenceLine": "series", "yAxisReferenceLine": "series",
    "y2AxisReferenceLine": "series2",
    "xAxisReferenceLine": "axis",
    "referenceLine": "series",          # generic (cartesian) constant line
}


def _reference_lines(visual):
    """PBI analytics-pane constant lines -> [{axis, value|expr, label, color, show}].
    Best-effort: PBIR records each line as objects.<key>[].properties with a
    `value` literal (constant) and optional displayName/lineColor."""
    out = []
    objs = visual.get("objects", {})
    for key, axis in REFLINE_OBJECT_AXIS.items():
        for item in objs.get(key, []):
            props = item.get("properties", {}) if isinstance(item, dict) else {}
            show = _literal(props.get("show", {}))
            if str(show).lower() == "false":
                continue
            value = _literal(props.get("value", {}))
            label = _literal(props.get("displayName", {})) or _literal(props.get("text", {}))
            color = _color_literal(props.get("lineColor", {})) or _color_literal(props.get("color", {}))
            if value is None:
                continue   # measure-bound / styling-only line — skip (no constant to plot)
            out.append({"axis": axis, "value": value,
                        "label": label, "color": color})
    return out


def _trend_line(visual):
    """PBI 'Trend line' analytics toggle (objects.trend show:true) -> {model}.
    PBI only offers a linear trend; Sigma's trendlines[].model = 'linear'."""
    for item in visual.get("objects", {}).get("trend", []):
        props = item.get("properties", {}) if isinstance(item, dict) else {}
        show = _literal(props.get("show", {}))
        if str(show).lower() == "true":
            return {"model": "linear"}
    return None


def _measure_color(visual):
    """bead (B) by-measure color: PBI 'Color saturation' / conditional fill-by-value
    on a bar/column/combo. PBIR encodes it under objects.dataPoint[].properties.fill
    as a fillRule whose gradient stops bind a measure (FieldDef/Aggregation), OR a
    flat colorSaturation. Returns {queryRef, scheme[], reverse} or None — the builder
    duplicates that measure onto a color:{by:scale} channel.

    We don't reproduce PBI's exact stops; we map to a 3-stop sequential scheme
    (low->high) and let the agent tune in Sigma. The signal we need is just WHICH
    measure drives the saturation."""
    objs = visual.get("objects", {})
    for item in objs.get("dataPoint", []) + objs.get("colorSaturation", []):
        props = item.get("properties", {}) if isinstance(item, dict) else {}
        fill = props.get("fill") or props.get("fillRule") or props.get("colorSaturation") or {}
        # the fillRule carries the driving measure under a FieldDef/Aggregation
        rule = (fill.get("fillRule") if isinstance(fill, dict) else None) or fill
        qr = _fillrule_measure(rule)
        if qr:
            stops = (rule.get("linearGradient2") or rule.get("linearGradient3") or {}) if isinstance(rule, dict) else {}
            lo = _color_literal((stops.get("min") or {}).get("color", {})) if isinstance(stops, dict) else None
            hi = _color_literal((stops.get("max") or {}).get("color", {})) if isinstance(stops, dict) else None
            scheme = [c for c in (lo, hi) if c] or ["#ffffcc", "#fd8d3c", "#bd0026"]
            return {"queryRef": qr, "scheme": scheme, "reverse": False}
    return None


def _fillrule_measure(rule):
    """The queryRef of the measure a fillRule's gradient binds, or None."""
    if not isinstance(rule, dict):
        return None
    # gradient stops nest the field under .min/.mid/.max .value, OR the rule
    # carries a top-level Aggregation/Measure under .field.
    for grad_key in ("linearGradient2", "linearGradient3"):
        grad = rule.get(grad_key)
        if isinstance(grad, dict):
            for stop in ("min", "mid", "max"):
                fld = (grad.get(stop) or {}).get("value") or (grad.get(stop) or {}).get("field")
                qr = _expr_queryref(fld) if fld else None
                if qr:
                    return qr
    fld = rule.get("field") or rule.get("expr")
    return _expr_queryref(fld) if fld else None


def _donut_label_style(visual):
    """PBI pie/donut detail-label style (objects.labels[].properties.labelStyle),
    e.g. 'Category, percent of total' / 'Data value'. Maps to Sigma donut
    dataLabel.labelDisplay so a percent-of-total donut migrates as percent, not $."""
    for item in (visual.get("objects", {}) or {}).get("labels", []):
        ls = _literal(((item or {}).get("properties", {}) or {}).get("labelStyle"))
        if ls:
            return str(ls)
    return None


def _card_value_color(visual):
    """PBI card/multiRowCard value font color (objects.labels[].properties.color)
    -> hex, or None. Style fidelity: PBI cards show the value in the theme accent;
    the builder puts this on the Sigma KPI `value.color`."""
    for item in (visual.get("objects", {}) or {}).get("labels", []):
        props = (item or {}).get("properties", {}) or {}
        node = props.get("color", {}) or {}
        # hex string, or {"theme": id, "percent": p} for a colour-picker theme swatch
        c = _static_color(node) or _color_literal(node)
        if c:
            return c
    return None


_DISPLAY_UNITS = {
    "0": "auto", "1": "none", "1000": "thousands", "1000000": "millions",
    "1000000000": "billions", "1000000000000": "trillions",
}


def _display_units(visual):
    """PBI number display units (objects.labels/callout/calloutValue[].properties.
    labelDisplayUnits) -> 'auto'|'none'|'thousands'|'millions'|... or None.

    PBI serializes this only when NON-default, so None means the report is on the
    default 'Auto' (which abbreviates large values, e.g. '$126K'). The builder
    treats None/anything-but-'none' as abbreviate; explicit 'none' = full
    precision. (Style fidelity §5.)"""
    objs = visual.get("objects", {}) or {}
    for key in ("labels", "callout", "calloutValue", "dataLabels"):
        for item in objs.get(key, []) or []:
            props = (item or {}).get("properties", {}) or {}
            du = _literal(props.get("labelDisplayUnits"))
            if du is not None:
                return _DISPLAY_UNITS.get(str(du).split(".")[0], "auto")
    return None


def _card_alignment(visual):
    """PBI card callout horizontal alignment (objects.callout/labels[].properties.
    alignment | horizontalAlignment) -> 'left'|'center'|'right' or None. The
    builder maps it to the Sigma kpi-chart layout.anchor; None -> centered
    default (PBI stat cards center). (Style fidelity §6.)"""
    objs = visual.get("objects", {}) or {}
    for key in ("callout", "calloutValue", "labels", "general"):
        for item in objs.get(key, []) or []:
            props = (item or {}).get("properties", {}) or {}
            a = _literal(props.get("alignment") or props.get("horizontalAlignment"))
            if a:
                return str(a).lower()
    return None


def _show_totals(visual, vtype):
    """PBI matrix/tableEx show a Grand Total by default -> True; honor an explicit
    off toggle -> False. Non-table visuals -> None (irrelevant)."""
    if vtype not in ("tableEx", "tableExV2", "pivotTable", "matrix"):
        return None
    objs = visual.get("objects", {}) or {}
    for key in ("total", "grandTotal", "subTotals"):
        for item in objs.get(key, []):
            show = _literal(((item or {}).get("properties", {}) or {}).get("show"))
            if show is False or str(show).lower() == "false":
                return False
    return True  # PBI default


def _cf_color(node):
    """A color node inside a table/matrix conditional-format fill rule. PBI writes
    several shapes: a bare {Literal:{Value:"'#fff'"}}, an {expr:{Literal:...}}, a
    {solid:{color:...}}, a {color:...} wrapper, or a palette-indexed
    {ThemeDataColor:{ColorId,Percent}} (no static hex -> None). Returns hex or None."""
    if not isinstance(node, dict):
        return None
    if "ThemeDataColor" in node:
        return None  # palette-indexed; can't resolve to a hex without the theme
    lit = (node.get("Literal") or {}).get("Value")
    if lit is not None:
        s = str(lit).strip().strip("'")
        return s if s.startswith("#") else None
    for k in ("expr", "solid", "color"):
        if k in node:
            c = _cf_color(node[k])
            if c:
                return c
    return None


def _fill_rule_scheme(fill_rule):
    """Ordered low->high hex scheme from a FillRule's linearGradient2/linearGradient3
    (the PBI color-scale). Returns a list of hex stops (min[,mid],max) or None."""
    if not isinstance(fill_rule, dict):
        return None
    for key in ("linearGradient2", "linearGradient3"):
        grad = fill_rule.get(key)
        if isinstance(grad, dict):
            stops = []
            for stop in ("min", "mid", "center", "max"):
                s = grad.get(stop)
                if isinstance(s, dict):
                    c = _cf_color(s.get("color"))
                    if c:
                        stops.append(c)
            return stops or None
    return None


# PBI QueryComparisonKind -> operator. Standard enum (confirmed live via a Fabric
# round-trip): 0 Equal, 1 GreaterThan, 2 GreaterThanOrEqual, 3 LessThan, 4 LessThanOrEqual.
_CMP_OP = {0: "=", 1: ">", 2: ">=", 3: "<", 4: "<="}


def _lit_value(node):
    """A PBI literal node {Literal:{Value:"'x'"|"400D"}} -> "x" / "400" (type suffix
    D/L/M/F stripped), or None."""
    v = (node or {}).get("Literal", {}).get("Value")
    if v is None:
        return None
    s = str(v).strip()
    if s.startswith("'") and s.endswith("'"):
        return s[1:-1]
    m = __import__("re").fullmatch(r"(-?\d+(?:\.\d+)?)[DLMF]?", s)
    return m.group(1) if m else s


def _parse_comparison(cmp):
    """A PBI Comparison {ComparisonKind, Left, Right} -> {op, value, driver} or None.
    `driver` is the queryRef of the field being tested (Left) so the emitter can
    check it matches the formatted column."""
    if not isinstance(cmp, dict):
        return None
    op = _CMP_OP.get(cmp.get("ComparisonKind"))
    val = _lit_value(cmp.get("Right"))
    if op is None or val is None:
        return None
    return {"op": op, "value": val, "driver": _expr_queryref(cmp.get("Left"))}


def _parse_condition(cond):
    """A rule's Condition -> list of comparisons. A single `Comparison` -> [one];
    an `And` of two comparisons (a range band) -> [two]. Returns None for shapes
    we don't model (Or, nested boolean) so the emitter routes them to coverage."""
    if not isinstance(cond, dict):
        return None
    if "Comparison" in cond:
        c = _parse_comparison(cond["Comparison"])
        return [c] if c else None
    if "And" in cond:
        left = _parse_condition(cond["And"].get("Left"))
        right = _parse_condition(cond["And"].get("Right"))
        return (left + right) if (left and right) else None
    return None


def _parse_conditional_cases(cond):
    """A rules-based CF `Conditional` {Cases[], Default?} -> {rules:[{comparisons,color}],
    default:hex}. Each case = a Condition (1-2 comparisons) + a Value color."""
    rules = []
    for case in cond.get("Cases", []) if isinstance(cond, dict) else []:
        comps = _parse_condition((case or {}).get("Condition", {}))
        color = _cf_color((case or {}).get("Value") or {})
        if comps and color:
            rules.append({"comparisons": comps, "color": color})
    return {"rules": rules, "default": _cf_color(cond.get("Default") or {}) if isinstance(cond, dict) else None}


def _conditional_formats(visual, vtype):
    """Table/matrix conditional formatting -> normalized CF records.

    PBI stores per-column CF in the visual's `objects`, in two places:
      - objects.values[]          : backColor / fontColor cell coloring. The color
                                    expr is either a FillRule (a color-scale
                                    `linearGradient2/3`, or a rules `ruleDefinition`)
                                    or a bare Measure (field-value color — a DAX
                                    measure returns the hex directly). Scoped by
                                    selector.metadata (= the target column queryRef).
      - objects.columnFormatting[]: dataBars (in-cell bars). Same selector.
    Returns a list of {target, property, mode, ...} the builder maps to Sigma
    element-level conditionalFormats. mode ∈ gradient | fieldValue | rules | dataBars.
    Non-table visuals -> None (CF is a table/matrix feature)."""
    if vtype not in ("tableEx", "tableExV2", "pivotTable", "matrix"):
        return None
    objs = visual.get("objects", {}) or {}
    out = []
    # cell coloring: objects.values[] backColor / fontColor
    for item in objs.get("values", []):
        if not isinstance(item, dict):
            continue
        target = (item.get("selector") or {}).get("metadata")
        if not target:
            continue  # global (unscoped) style, not per-column CF
        props = item.get("properties", {}) or {}
        for prop_key, sigma_prop in (("backColor", "background"), ("fontColor", "font")):
            prop = props.get(prop_key)
            if not isinstance(prop, dict):
                continue
            expr = ((((prop.get("solid") or {}).get("color")) or {}).get("expr")) or {}
            rule = expr.get("FillRule")
            if isinstance(rule, dict):
                scheme = _fill_rule_scheme(rule.get("FillRule") or {})
                if scheme:
                    out.append({"target": target, "property": sigma_prop,
                                "mode": "gradient", "scheme": scheme,
                                "input": _expr_queryref(rule.get("Input"))})
                else:
                    # a FillRule with no gradient we recognize — surface it so the
                    # builder routes it to coverage instead of silently dropping.
                    out.append({"target": target, "property": sigma_prop,
                                "mode": "rules", "unresolved": True,
                                "input": _expr_queryref(rule.get("Input"))})
                continue
            # rules-based (thresholds): PBI serializes "Format style: Rules" as a
            # `Conditional` {Cases:[{Condition, Value(color)}], Default} expression
            # (NOT a FillRule) — confirmed against real PBIR (microsoft/fabric-toolbox).
            cond = expr.get("Conditional")
            if isinstance(cond, dict):
                parsed = _parse_conditional_cases(cond)
                rec = {"target": target, "property": sigma_prop, "mode": "rules",
                       "rules": parsed["rules"]}
                if parsed["default"]:
                    rec["default"] = parsed["default"]
                if not parsed["rules"]:
                    rec["unresolved"] = True  # Conditional we couldn't model -> coverage
                out.append(rec)
                continue
            # field-value: the color IS a measure (no wrapper). A bare
            # Literal/ThemeDataColor here is static styling, not CF -> skipped.
            mqr = _expr_queryref(expr)
            if mqr:
                out.append({"target": target, "property": sigma_prop,
                            "mode": "fieldValue", "measure": mqr})
    # data bars: objects.columnFormatting[] dataBars
    for item in objs.get("columnFormatting", []):
        if not isinstance(item, dict):
            continue
        target = (item.get("selector") or {}).get("metadata")
        db = (item.get("properties", {}) or {}).get("dataBars")
        if not target or not isinstance(db, dict):
            continue
        out.append({"target": target, "property": "background", "mode": "dataBars",
                    "positive": _color_literal(db.get("positiveColor")),
                    "negative": _color_literal(db.get("negativeColor"))})
    return out or None


def _report_theme(defn):
    """Report base-theme name (themeCollection.baseTheme.name), e.g. 'CY24SU10'.
    Drives lib/pbi_theme.rb's palette selection. None -> builder uses PBI default."""
    try:
        rep = json.load(open(os.path.join(defn, "report.json"), encoding="utf-8"))
        return ((rep.get("themeCollection", {}) or {}).get("baseTheme", {}) or {}).get("name")
    except Exception:
        return None


def _static_color(node):
    """A static color node -> '#RRGGBB' | {"theme": ColorId, "percent": p} | None.
    Accepts {solid:{color:{expr:{Literal|ThemeDataColor}}}} and the bare inner shapes."""
    if not isinstance(node, dict):
        return None
    tdc = node.get("ThemeDataColor")
    if isinstance(tdc, dict):
        try:
            return {"theme": int(tdc.get("ColorId")), "percent": float(tdc.get("Percent") or 0)}
        except (TypeError, ValueError):
            return None
    lit = (node.get("Literal") or {}).get("Value")
    if lit is not None:
        s = str(lit).strip().strip("'")
        return s if s.startswith("#") else None
    for k in ("solid", "color", "expr"):
        if k in node:
            c = _static_color(node[k])
            if c is not None:
                return c
    return None


def _bool_prop(props, key, default):
    """Literal boolean property with an explicit default for an ABSENT key."""
    if key not in props:
        return default
    v = _literal(props.get(key))
    if v is None:
        return default
    return str(v).strip().lower() == "true"


def _column_formats(visual, vtype):
    """Static per-column fills of a table/matrix: objects.columnFormatting[] entries
    {properties:{backColor, fontColor, styleHeader, styleValues, styleSubtotals,
    styleTotal}, selector:{metadata: queryRef}}. Returns a list of
    {target, back, font, header, values, subtotals, total} (colors are '#hex' or
    {"theme": id, "percent": p}), or None when there are none. An ABSENT styleValues
    means TRUE (verified against PBI renders); absent styleHeader/styleTotal = false,
    absent styleSubtotals = true. Entries that carry neither a back nor a font color
    (e.g. data bars only) are skipped."""
    if vtype not in ("tableEx", "tableExV2", "pivotTable", "matrix"):
        return None
    out = []
    for item in (visual.get("objects", {}) or {}).get("columnFormatting", []) or []:
        if not isinstance(item, dict):
            continue
        target = (item.get("selector") or {}).get("metadata")
        props = item.get("properties", {}) or {}
        if not target:
            continue
        back = _static_color(props.get("backColor"))
        font = _static_color(props.get("fontColor"))
        if back is None and font is None:
            continue
        out.append({"target": target, "back": back, "font": font,
                    "header": _bool_prop(props, "styleHeader", False),
                    "values": _bool_prop(props, "styleValues", True),
                    "subtotals": _bool_prop(props, "styleSubtotals", True),
                    "total": _bool_prop(props, "styleTotal", False)})
    return out or None


def _hex_list(colors):
    if not isinstance(colors, list) or not colors:
        return None
    out = [str(c).strip() for c in colors]
    ok = all(__import__("re").fullmatch(r"#[0-9A-Fa-f]{6}", c) for c in out)
    return out if ok else None


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _report_theme_colors(defn):
    """The report theme's own dataColors (custom theme overrides the base theme), or
    None. Base theme: StaticResources/SharedResources/BaseThemes/<name>.json; custom:
    StaticResources/RegisteredResources/<file> (found via report.json resourcePackages,
    else by the customTheme name). `defn` is <pbir>/definition."""
    root = os.path.dirname(os.path.abspath(defn))
    rep = _read_json(os.path.join(defn, "report.json")) or {}
    tc = rep.get("themeCollection", {}) or {}
    colors = None
    base_name = (tc.get("baseTheme") or {}).get("name")
    if base_name:
        base = _read_json(os.path.join(root, "StaticResources", "SharedResources",
                                       "BaseThemes", f"{base_name}.json"))
        colors = _hex_list((base or {}).get("dataColors"))
    custom = tc.get("customTheme") or {}
    cname = custom.get("name")
    if cname:
        reg = os.path.join(root, "StaticResources", "RegisteredResources")
        cands = []
        for pkg in rep.get("resourcePackages", []) or []:
            for it in (pkg or {}).get("items", []) or []:
                if isinstance(it, dict) and it.get("name") == cname and it.get("path"):
                    cands.append(os.path.join(reg, os.path.basename(str(it["path"]))))
        cands.append(os.path.join(reg, cname))
        cands.append(os.path.join(reg, f"{cname}.json"))
        for c in cands:
            th = _read_json(c)
            cc = _hex_list((th or {}).get("dataColors"))
            if cc:
                colors = cc
                break
    return colors


def _sync_group(visual):
    """PBIR visual.syncGroup.groupName for cross-page slicer mirroring."""
    group = (visual.get("syncGroup") or {}).get("groupName")
    return str(group).strip() if group is not None and str(group).strip() else None


def _from_entities(filter_obj):
    """{alias: Entity} from a Version-2 query filter's From[]."""
    return {f.get("Name"): f.get("Entity") for f in (filter_obj.get("From") or [])
            if isinstance(f, dict) and f.get("Name") and f.get("Entity")}


def _column_ref(expr, entities):
    """Entity.Property for a Column expression whose SourceRef is an Entity or a
    From alias; None otherwise."""
    col = (expr or {}).get("Column") if isinstance(expr, dict) else None
    if not isinstance(col, dict) or not col.get("Property"):
        return None
    src = (col.get("Expression") or {}).get("SourceRef") or {}
    ent = src.get("Entity") or entities.get(src.get("Source"))
    return f"{ent}.{col['Property']}" if ent else None


def _selection_literal(node):
    """Typed decode of one saved-selection literal -> (ok, value). Version-2 query
    literals: 'text' (quotes doubled to escape), 2026L int, 1.5D / 2D / 1M double,
    true/false, null, datetime'...' / date'...'. ok=False for anything else so the
    whole selection is recorded as unsupported rather than guessed."""
    raw = (node or {}).get("Literal", {}).get("Value") if isinstance(node, dict) else None
    if raw is None:
        return False, None
    s = str(raw).strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return True, s[1:-1].replace("''", "'")
    low = s.lower()
    if low == "null":
        return True, None
    if low in ("true", "false"):
        return True, low == "true"
    m = re.fullmatch(r"(?:datetime|date)'([^']*)'", s, re.I)
    if m:
        return True, m.group(1)
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)([LDMF]?)", s, re.I)
    if m:
        num, suffix = m.group(1), m.group(2).upper()
        if suffix == "L" or (not suffix and "." not in num):
            return (True, int(num)) if "." not in num else (False, None)
        return True, float(num)
    return False, None


def _saved_selection(general_props, slicer_field):
    """Saved slicer selection (visual.objects.general[].properties.filter.filter, a
    Version-2 query filter) -> ({mode, column, values, has_null}, None), or
    (None, reason) when it is not a plain In / Not(In) list over one column.
    `values` are typed JSON values with null removed (has_null carries it)."""
    flt = ((general_props or {}).get("filter") or {}).get("filter")
    if not isinstance(flt, dict):
        return None, None
    where = flt.get("Where") or []
    if len(where) != 1:
        return None, "multiple-conditions" if where else "no-condition"
    cond = (where[0] or {}).get("Condition") or {}
    exclude = False
    node = cond
    if "Not" in cond:
        exclude, node = True, (cond["Not"].get("Expression") or {})
    in_node = node.get("In") if isinstance(node, dict) else None
    if not isinstance(in_node, dict):
        return None, "not-an-in-list"
    exprs = in_node.get("Expressions") or []
    if len(exprs) != 1:
        return None, "multi-column-key"
    entities = _from_entities(flt)
    column = _column_ref(exprs[0], entities) or _field_ref(slicer_field)
    if not column:
        return None, "unresolved-column"
    if not exclude:
        flag = ((general_props.get("isInvertedSelectionMode") or {}).get("expr") or {}).get("Literal", {}).get("Value")
        exclude = str(flag).strip("'").lower() == "true"
    values, has_null = [], False
    for row in in_node.get("Values") or []:
        if not (isinstance(row, list) and len(row) == 1):
            return None, "multi-column-key"
        ok, val = _selection_literal(row[0])
        if not ok:
            return None, "unmodeled-literal"
        if val is None:
            has_null = True
        else:
            values.append(val)
    return {"mode": "exclude" if exclude else "include", "column": column,
            "values": values, "has_null": has_null}, None


def _display_names(visual, query_state):
    """{queryRef: display name} for fields the report author renamed. Sources, in
    priority order: projection.displayName, objects.columnProperties[].displayName
    (selector.metadata = queryRef), query.queryMetadata.Select[].Restatement (only when it
    differs from the field's own leaf). Keyed like bindings (_projection_ref)."""
    out = {}
    aliases = {}
    for blk in (query_state or {}).values():
        for p in (blk or {}).get("projections", []):
            if not isinstance(p, dict):
                continue
            ref = _projection_ref(p)
            if not ref:
                continue
            for a in (p.get("queryRef"), p.get("nativeQueryRef")):
                if a:
                    aliases[a] = ref
            dn = p.get("displayName")
            if isinstance(dn, str) and dn.strip():
                out[ref] = dn.strip()
    cp = (visual.get("objects") or {}).get("columnProperties")
    items = cp if isinstance(cp, list) else []
    for item in items:
        props = (item or {}).get("properties") or {}
        meta = ((item or {}).get("selector") or {}).get("metadata")
        dn = _literal(props.get("displayName"))
        if meta and dn:
            out.setdefault(aliases.get(meta, meta), dn)
    if isinstance(cp, dict):
        for meta, props in cp.items():
            dn = _literal((props or {}).get("displayName")) if isinstance(props, dict) else None
            if dn:
                out.setdefault(aliases.get(meta, meta), dn)
    sel = ((visual.get("query") or {}).get("queryMetadata") or {}).get("Select") or []
    for item in sel:
        name, rest = (item or {}).get("Name"), (item or {}).get("Restatement")
        if name and isinstance(rest, str) and rest.strip():
            ref = aliases.get(name, name)
            leaf = ref.split(".")[-1].rstrip(")")
            if rest.strip() != leaf:
                out.setdefault(ref, rest.strip())
    return out


def _header_title(visual):
    """A slicer's visible header title (objects.header[].properties.text) when the header
    is not turned off; None otherwise."""
    for item in (visual.get("objects") or {}).get("header", []):
        props = (item or {}).get("properties") or {}
        if _literal(props.get("show")) == "false":
            return None
        t = _literal(props.get("text"))
        if t:
            return t
    return None


def _absolute_positions(visuals):
    """PBIR positions of a member of a visualGroup are RELATIVE to the group, and groups
    nest. Resolve absolute x/y by summing the offsets up the parent chain; the raw
    relative values are kept as x_rel / y_rel (only on grouped members)."""
    by_id = {r["visual_id"]: r for r in visuals}
    rel = {r["visual_id"]: (r["x"], r["y"]) for r in visuals}
    cache = {}

    def absxy(vid, seen=()):
        if vid in cache:
            return cache[vid]
        rx, ry = rel[vid]
        parent = by_id[vid].get("parent_group")
        if parent and parent in by_id and parent not in seen and parent != vid:
            px, py = absxy(parent, seen + (vid,))
            rx, ry = rx + px, ry + py
        cache[vid] = (rx, ry)
        return cache[vid]

    for r in visuals:
        if r.get("parent_group") and r["parent_group"] in by_id:
            r["x_rel"], r["y_rel"] = rel[r["visual_id"]]
    for r in visuals:
        r["x"], r["y"] = absxy(r["visual_id"])


def _slicer_state(visual, query_state):
    if visual.get("visualType") != "slicer":
        return None
    objects = visual.get("objects") or {}
    mode = next((item.get("properties", {}).get("mode", {}).get("expr", {}).get("Literal", {}).get("Value")
                 for item in objects.get("data", [])), None)
    projections = (query_state.get("Values") or {}).get("projections", [])
    field = projections[0].get("field") if len(projections) == 1 else None
    result = {"mode": mode.strip("'") if isinstance(mode, str) else None}
    for item in objects.get("general", []):
        props = item.get("properties", {})
        predicate = props.get("filter", {}).get("filter")
        if predicate:
            result["has_saved_filter"] = True
            if field:
                result["selection"] = _filter_signal({"field": field, "type": "Categorical", "filter": predicate}, "slicer", numeric=True)
            # F14: the typed, builder-facing contract (see refs/pbi-filter-spec.md)
            sel, why = _saved_selection(props, field)
            if sel:
                result["saved_selection"] = sel
            elif why:
                result["saved_selection_unsupported"] = why
            break
    return result


def extract(pbir_dir):
    defn = os.path.join(pbir_dir, "definition")
    if not os.path.isdir(defn):
        sys.exit(f"no definition/ under {pbir_dir} — is this a PBIR folder?")
    pages_meta = json.load(open(os.path.join(defn, "pages", "pages.json"), encoding="utf-8"))
    page_order = pages_meta.get("pageOrder", [])
    out_pages = []
    for pname in page_order:
        pdir = os.path.join(defn, "pages", pname)
        page = json.load(open(os.path.join(pdir, "page.json"), encoding="utf-8"))
        visuals = []
        vroot = os.path.join(pdir, "visuals")
        for vid in sorted(os.listdir(vroot)) if os.path.isdir(vroot) else []:
            vf = os.path.join(vroot, vid, "visual.json")
            if not os.path.exists(vf):
                continue
            v = json.load(open(vf, encoding="utf-8"))
            pos = v.get("position", {})
            visual = v.get("visual", {})
            vtype = visual.get("visualType", "unknown")
            qs = visual.get("query", {}).get("queryState", {})
            # per-field numeric format (queryRef -> format string), when PBIR inlines it
            formats = {}
            for _role, _blk in (qs or {}).items():
                for _p in _blk.get("projections", []):
                    if isinstance(_p, dict):
                        _qr = _projection_ref(_p)
                        _f = _proj_format(_p)
                        if _qr and _f:
                            formats[_qr] = _f
            rec = {
                "visual_id": v.get("name", vid),
                "visual_type": vtype,
                "title": _visual_title(visual),
                "sigma_kind": (_vkr := _VK.resolve_or_guidance(vtype))["builder_kind"] or _vkr["role_class"],
            # role_class = what the visual DOES, so the coverage gate can tell a
            # FUNCTIONAL loss (a lost slicer = the page lost its filter) from a
            # cosmetic one; guidance names the closest Sigma construct.
            "role_class": _vkr["role_class"],
            "sigma_target": _vkr["sigma_target"],
            "viz_guidance": _vkr["guidance"],
            "viz_catalog": _vkr["catalog"],
            "approximate": _vkr["approximate"],
                "orientation": "horizontal" if vtype in HBAR_TYPES else None,
                "stacking": _stacking(vtype) if _vkr["builder_kind"] in ("bar", "area") else None,
                "x": pos.get("x", 0), "y": pos.get("y", 0),
                "w": pos.get("width", 0), "h": pos.get("height", 0),
                "z": pos.get("z", 0),
                "parent_group": v.get("parentGroupName"),
                "bindings": _role_bindings(qs, vtype),
                # G22: bindings are field-derived (Entity.Property); this keeps the
                # projection's cached queryRef as an alias where the two differ.
                "binding_aliases": _binding_aliases(qs),
                # PBIR synced slicers carry visual.syncGroup. Members with the
                # same groupName mirror one filter across pages; the builder
                # emits the first as the primary and later members as Sigma
                # controlType:synced copies.
                "sync_group": _sync_group(visual),
                "slicer_state": _slicer_state(visual, qs),
                # Full ordered hierarchy for native Sigma controlType:drill.
                # bindings above intentionally keeps only the active level.
                "drill": _drill_signal(qs),
                # matrix Rows/Columns level detail (builder's collapsed-start note)
                "matrix_levels": _matrix_levels(qs, vtype),
                # bead f972: visual sort ({queryRef, direction asc|desc}) or None
                "sort": _sort_signal(visual),
                "formats": formats,
                # bead n9u9: PBI data-label toggle (objects.labels show) — true/false/None
                "data_labels": _obj_flag(visual, "labels"),
                # pie/donut detail-label style -> Sigma donut dataLabel.labelDisplay
                "label_style": _donut_label_style(visual),
                # bead ry0n: PBI legend toggle (objects.legend show) — true/false/None
                "legend": _obj_flag(visual, "legend"),
                # bead (A) reference lines: PBI analytics-pane constant lines ->
                # Sigma refMarks (wrapped value, label.visibility:'shown').
                "ref_lines": _reference_lines(visual),
                # bead (A) trend line: PBI 'Trend line' analytics toggle.
                "trend_line": _trend_line(visual),
                # bead (B) by-measure color: 'Color saturation' / FX fill-by-value
                # -> Sigma color:{by:scale, column:<dup measure>, scheme}.
                "measure_color": _measure_color(visual),
                # style fidelity: PBI card value font color -> Sigma KPI value.color
                "value_color": _card_value_color(visual),
                # style fidelity: PBI matrix/tableEx Grand Total (default on) ->
                # Sigma pivot-table totals:{showGrandTotals} (builder re-expresses a
                # grouped table as a pivot when set).
                "show_totals": _show_totals(visual, vtype),
                # style fidelity §5: PBI number display units (None = default
                # 'Auto' = abbreviate). Builder emits compact d3 `s` format on
                # KPI/chart measure columns to match PBI's "$126K" look.
                "display_units": _display_units(visual),
                # style fidelity §6: PBI card callout alignment -> KPI layout.anchor
                # (None = centered default).
                "value_align": _card_alignment(visual),
                # released element style surface: preserve literal PBI fills.
                "style": _background_style(visual),
                # table/matrix conditional formatting (background/font color-scales,
                # rules, field-value measures, data bars) -> Sigma conditionalFormats.
                "conditional_formats": _conditional_formats(visual, vtype),
                # visual-level Filters-pane filters -> Sigma element filters ([bead])
                # G24: a slicer's OWN visual-level filters (e.g. exclude-blank on its
                # list) are not selections -> scope "slicer-self", so nothing may turn
                # them into a control default.
                "filters": _filter_signals(
                    v, "slicer-self" if (vtype == "slicer" or _vkr["role_class"] == "control") else "visual"),
            }
            # CF selector.metadata is a queryRef too: re-key it to the field-derived ref
            _alias_to_ref = {a: r for r, a in rec["binding_aliases"].items()}
            for _cf in rec["conditional_formats"] or []:
                _cf["target"] = _alias_to_ref.get(_cf["target"], _cf["target"])
            # static per-column fills (columnFormatting) — emitted ONLY when present so
            # reports without them keep byte-identical signals.
            _colfmt = _column_formats(visual, vtype)
            if _colfmt:
                for _cfm in _colfmt:
                    _cfm["target"] = _alias_to_ref.get(_cfm["target"], _cfm["target"])
                rec["column_formats"] = _colfmt
            if rec["sigma_kind"] == "text":
                rec["text"] = _textbox_body(visual)
            # G30: visual.json top-level isHidden. Emitted ONLY when true so a
            # report with no hidden visuals produces byte-identical signals.
            if v.get("isHidden") is True:
                rec["hidden"] = True
            _dn = _display_names(visual, qs)
            if _dn:
                rec["display_names"] = _dn
            if vtype == "slicer":
                _ht = _header_title(visual)
                if _ht:
                    rec["header_title"] = _ht
            visuals.append(rec)
        _absolute_positions(visuals)
        _propagate_group_hidden(visuals)
        visuals.sort(key=lambda r: (r["y"], r["x"]))
        # Visual-interaction overrides (slicer "edit interactions"): page.json
        # carries them as visualInteractions[{source, target, type}] ONLY when an
        # author edited them (absent = PBI defaults: slicers filter the page).
        # Normalized here so the workbook builder can honor a "NoFilter" edit
        # when wiring control targets (control-targeting wave, workstream B).
        interactions = []
        for ia in (page.get("visualInteractions") or []):
            if isinstance(ia, dict) and ia.get("source") and ia.get("target"):
                interactions.append({"source": ia["source"], "target": ia["target"],
                                     "type": str(ia.get("type", "")).lower()})
        out_pages.append({
            "page_id": page.get("name", pname),
            "page_title": page.get("displayName", pname),
            "page_w": page.get("width", 1280),
            "page_h": page.get("height", 720),
            "style": _background_style(page),
            "visuals": visuals,
            "interactions": interactions,
            # page-level Filters-pane filters -> Sigma page/master filters ([bead])
            "filters": _filter_signals(page, "page"),
        })
    # report-level filters (definition/report.json filterConfig)
    report_json = {}
    _rp = os.path.join(defn, "report.json")
    if os.path.exists(_rp):
        try:
            report_json = json.load(open(_rp, encoding="utf-8"))
        except Exception:
            report_json = {}
    sig = {"source": "pbir", "pbir_dir": pbir_dir,
            # style fidelity: report base-theme name -> Sigma settings.theme.overrides palette
            "theme": _report_theme(defn),
            "filters": _filter_signals(report_json, "report"),
            # G30: report bookmarks (visibility state per bookmark). With each
            # visual's `hidden` flag this separates permanently hidden visuals
            # (hidden, shown by no bookmark) from bookmark-toggled ones.
            "bookmarks": _bookmarks(defn, out_pages),
            "pages": out_pages}
    # the theme's own dataColors (custom over base) — emitted whenever a theme JSON with
    # valid dataColors is found (additive key; absent otherwise).
    _tdc = _report_theme_colors(defn)
    if _tdc:
        sig["theme_data_colors"] = _tdc
    return sig


# ── Visual visibility + bookmarks (G30) ────────────────────────────────────────
def _propagate_group_hidden(visuals):
    """A member of a hidden visual group (at any nesting depth) is hidden too —
    PBIR stores isHidden on the group container only."""
    parent = {r["visual_id"]: r.get("parent_group") for r in visuals}
    hidden = {r["visual_id"] for r in visuals if r.get("hidden")}
    if not hidden:
        return
    for r in visuals:
        seen, g = set(), r.get("parent_group")
        while g and g not in seen:
            if g in hidden:
                r["hidden"] = True
                break
            seen.add(g)
            g = parent.get(g)


def _bm_visibility(section, sink):
    """Collect (hides, shows, spotlight) container names from one bookmark
    section. `visualContainers` entries are SHOWN unless display.mode is hidden;
    `visualContainerGroups` entries carry isHidden and may nest their members
    under `children`."""
    hides, shows, spot = sink
    for name, st in ((section.get("visualContainers") or {}).items()):
        mode = ((((st or {}).get("singleVisual") or {}).get("display")) or {}).get("mode")
        if mode == "hidden":
            hides.append(name)
        elif mode in ("spotlight", "maximize"):
            spot.append(name)
        else:
            shows.append(name)
    for gname, g in ((section.get("visualContainerGroups") or {}).items()):
        g = g or {}
        (hides if g.get("isHidden") is True else shows).append(gname)
        if g.get("children"):
            _bm_visibility({"visualContainers": g["children"]}, sink)


def _bookmark_files(bdir):
    """Bookmark files in bookmarks.json order (folders flattened), then any not
    indexed, name-sorted. Missing or unreadable entries are skipped."""
    on_disk = {}
    for fn in sorted(os.listdir(bdir)):
        if fn.endswith(".bookmark.json"):
            on_disk[fn[:-len(".bookmark.json")]] = os.path.join(bdir, fn)
    order = []

    def walk(items):
        for it in items or []:
            if isinstance(it, dict):
                if it.get("name"):
                    order.append(it["name"])
                walk(it.get("children"))

    idx = os.path.join(bdir, "bookmarks.json")
    if os.path.exists(idx):
        try:
            walk(json.load(open(idx, encoding="utf-8")).get("items"))
        except Exception:
            pass
    ordered = [n for n in dict.fromkeys(order) if n in on_disk]
    return [on_disk[n] for n in ordered] + [p for n, p in on_disk.items() if n not in ordered]


def _bookmarks(defn, pages):
    bdir = os.path.join(defn, "bookmarks")
    if not os.path.isdir(bdir):
        return []
    members = {}   # group id -> member visual ids (any depth, via parent_group)
    for pg in pages:
        for r in pg["visuals"]:
            if r.get("parent_group"):
                members.setdefault(r["parent_group"], []).append(r["visual_id"])

    def expand(ids):
        out, stack = [], list(ids)
        while stack:
            n = stack.pop(0)
            if n not in out:
                out.append(n)
                stack = list(members.get(n, [])) + stack
        return out

    result = []
    for path in _bookmark_files(bdir):
        try:
            b = json.load(open(path, encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(b, dict):
            continue
        expl = b.get("explorationState") or {}
        opts = b.get("options") or {}
        sink = ([], [], [])
        for sec in (expl.get("sections") or {}).values():
            _bm_visibility(sec or {}, sink)
        hides, shows, spot = sink
        suppress = opts.get("suppressDisplay") is True
        targets = None
        if opts.get("applyOnlyToTargetVisuals") is True:
            targets = list(opts.get("targetVisualNames") or [])
        if suppress:
            hides, shows, spot = [], [], []
        elif targets is not None:
            allowed = set(expand(targets))
            hides = [n for n in hides if n in allowed]
            shows = [n for n in shows if n in allowed]
            spot = [n for n in spot if n in allowed]
        hides_x = expand(hides)
        hidden_set = set(hides_x)
        # a visual the bookmark hides is never also shown by it (a shown group expands to
        # members the same bookmark hides explicitly)
        shows_x = [n for n in expand(shows) if n not in hidden_set]
        result.append({
            "name": b.get("name") or os.path.basename(path)[:-len(".bookmark.json")],
            "display_name": b.get("displayName") or b.get("name"),
            "page_id": expl.get("activeSection"),
            "hides": hides_x,
            "shows": shows_x,
            "spotlight": spot,
            "applies_to": targets,
            "suppress_display": suppress,
        })
    return result


# ── Report/page/visual FILTER extraction ([bead]) ────────────────────
# Power BI stores real Filters-pane filters the extractor never read before, so
# migrated elements shipped UNFILTERED (over-broad data). Parse them here into
# normalized signals; the builder applies them (page/report -> master filter,
# visual -> element filter) and degrades unsupported shapes to coverage. Shapes +
# the verbatim real fixtures they were built from: refs/pbi-filter-spec.md /
# fixtures/pbir-filters.json.
_REL_TIMEUNIT = {0: "day", 1: "week", 2: "month", 3: "year"}  # INTERNAL DateSpan/DateAdd enum


def _filter_lit(node, numeric=False):
    """Typed literal decode for the FILTER path (bool/null preserved; text always
    from single-quotes; numeric type-suffix stripped). Separate from _lit_value so
    the conditional-formatting callers are unaffected."""
    v = (node or {}).get("Literal", {}).get("Value")
    if v is None:
        return None
    s = str(v).strip()
    if s.startswith("'") and s.endswith("'"):
        return s[1:-1].replace("''", "'")            # text — always
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low == "null":
        return None
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)[dlmf]?", s, re.I)
    if m and numeric:
        return float(m.group(1)) if "." in m.group(1) else int(m.group(1))
    return m.group(1) if m else s


def _filter_target(entry):
    """queryRef of the field a filter targets: PBIR `field`, classic `expression`,
    else the first filterExpressionMetadata expression."""
    fld = entry.get("field") or entry.get("expression")
    qr = _expr_queryref(fld) if fld else None
    if not qr:
        exprs = (entry.get("filterExpressionMetadata") or {}).get("expressions") or []
        if exprs:
            qr = _expr_queryref(exprs[0])
    return qr


def _in_values(in_node, numeric=False):
    """In.Values rows-of-tuples -> flat value list (single-column filters)."""
    out = []
    for row in (in_node or {}).get("Values", []) or []:
        if isinstance(row, list) and row:
            out.append(_filter_lit(row[0], numeric=numeric))
    return out


def _relative_window(where0):
    """Decode a RelativeDate Where into {anchor,n,unit,includeToday} or None.
    Between(DateAdd(-N unit)..Now) = last-N; Comparison(=DateSpan(Now,unit)) = this."""
    cond = (where0 or {}).get("Condition") or {}
    btw = cond.get("Between")
    if isinstance(btw, dict):
        lb = (((btw.get("LowerBound") or {}).get("DateSpan") or {}).get("Expression") or {})
        outer = lb.get("DateAdd") or {}
        amt, unit = outer.get("Amount"), outer.get("TimeUnit")
        if amt is not None and unit in _REL_TIMEUNIT:
            inner = ((outer.get("Expression") or {}).get("DateAdd") or {})
            include_today = inner.get("Amount") == 1 and inner.get("TimeUnit") == 0
            anchor = "last" if amt < 0 else "next"
            return {"anchor": anchor, "n": abs(int(amt)), "unit": _REL_TIMEUNIT[unit], "includeToday": include_today}
    cmp = cond.get("Comparison")
    if isinstance(cmp, dict) and cmp.get("ComparisonKind") == 0:
        ds = (cmp.get("Right") or {}).get("DateSpan") or {}
        if "Now" in (ds.get("Expression") or {}) and ds.get("TimeUnit") in _REL_TIMEUNIT:
            return {"anchor": "this", "n": 0, "unit": _REL_TIMEUNIT[ds["TimeUnit"]], "includeToday": True}
    return None


def _topn_signal(entry):
    """TopN: N from the subquery's Query.Top, ranking from its OrderBy. None if the
    slot was never configured (no subquery)."""
    for frm in ((entry.get("filter") or {}).get("From") or []):
        sub = ((frm.get("Expression") or {}).get("Subquery") or {}).get("Query")
        if isinstance(sub, dict) and sub.get("Top") is not None:
            ob = (sub.get("OrderBy") or [{}])[0]
            rank_expr = ob.get("Expression") or {}
            rank_by = _expr_queryref(rank_expr) or _expr_queryref((rank_expr.get("Aggregation") or {}).get("Expression"))
            return {"n": int(sub["Top"]),
                    "direction": "asc" if ob.get("Direction") == 1 else "desc",
                    "rankBy": rank_by}
    return None


def _is_auto_drill(entry):
    hc = entry.get("howCreated")
    if isinstance(hc, str):
        return hc.lower() in ("auto", "drill")
    return hc == 2  # int: 2=Drill (3/4=Include/Exclude carry real predicates; 0 ambiguous->keep)


def _filter_signal(entry, scope, numeric=False):
    """One filter entry -> a normalized signal, or None to skip (Auto/Drill)."""
    if not isinstance(entry, dict) or _is_auto_drill(entry):
        return None
    target = _filter_target(entry)
    ftype = str(entry.get("type", ""))
    inverted = str((((entry.get("objects") or {}).get("general") or [{}])[0].get("properties", {})
                    .get("isInvertedSelectionMode", {}).get("expr", {}).get("Literal", {}).get("Value", ""))).strip("'").lower() == "true"
    sig = {"scope": scope, "target": target, "raw_type": ftype}
    where = ((entry.get("filter") or {}).get("Where") or [])
    where0 = where[0] if where else None
    # no predicate persisted (field-only card / empty TopN / filters:[])
    if where0 is None:
        sig.update({"type": "list" if ftype != "TopN" else "top-n", "predicate": "none",
                    "values": [], "mode": "exclude" if inverted else "include"})
        return sig
    cond = (where0.get("Condition") or {})
    # RelativeDate
    if ftype == "RelativeDate" or "Between" in cond:
        win = _relative_window(where0)
        if win:
            sig.update({"type": "date-range", "window": win, "mode": "include"})
            return sig
    # TopN
    if ftype == "TopN":
        tn = _topn_signal(entry)
        if tn:
            sig.update({"type": "top-n", **tn, "mode": "include"})
            return sig
        sig.update({"type": "top-n", "predicate": "none"})
        return sig
    # Not(...) exclude wrapper (Not(In) / Not(Or(In,In)))
    if "Not" in cond:
        inner = (cond["Not"].get("Expression") or {})
        if "In" in inner:
            exprs = (inner["In"].get("Expressions") or [])
            if len(exprs) > 1:
                sig.update({"type": "list", "unsupported": "multi-column-key", "mode": "exclude"})
                return sig
            vals = _in_values(inner["In"], numeric=numeric)
            sig.update({"type": "list", "mode": "exclude", "values": vals})
            return sig
        sig.update({"type": "condition", "unsupported": "not-expression", "mode": "exclude"})
        return sig
    # In (include / exclude via inverted flag)
    if "In" in cond:
        exprs = (cond["In"].get("Expressions") or [])
        if len(exprs) > 1:
            sig.update({"type": "list", "unsupported": "multi-column-key"})
            return sig
        vals = _in_values(cond["In"], numeric=numeric)
        sig.update({"type": "list", "mode": "exclude" if inverted else "include", "values": vals})
        return sig
    # Contains / StartsWith text ops
    if "Contains" in cond or "StartsWith" in cond:
        op = "contains" if "Contains" in cond else "starts-with"
        node = cond.get("Contains") or cond.get("StartsWith")
        sig.update({"type": "condition", "op": op, "value": _filter_lit((node or {}).get("Right")), "mode": "include"})
        return sig
    # Comparison / And range (measure-target -> coverage)
    left_is_measure = isinstance((entry.get("field") or {}).get("Measure"), dict) or \
        isinstance((cond.get("Comparison") or {}).get("Left", {}).get("Measure"), dict)
    parsed = _parse_condition(cond)
    if parsed:
        if left_is_measure:
            sig.update({"type": "measure-filter", "condition": parsed, "unsupported": "post-aggregate"})
            return sig
        sig.update({"type": "number-range", "condition": parsed, "mode": "include"})
        return sig
    # And with a Not(==null) arm the base walker rejects, or any other tree -> coverage
    sig.update({"type": "condition", "unsupported": "unmodeled-condition"})
    return sig


def _filter_signals(container, scope):
    """Normalize a container's filters (PBIR filterConfig.filters[]) into signals.
    `container` is a page.json / visual.json-visual / report.json dict."""
    fc = container.get("filterConfig") or {}
    filters = fc.get("filters")
    if filters is None:
        raw = container.get("filters")           # classic (string) or already-list
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = []
        filters = raw if isinstance(raw, list) else []
    out = []
    for entry in filters:
        s = _filter_signal(entry, scope)
        if s:
            out.append(s)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pbir-dir", default="/tmp/pbir")
    ap.add_argument("--workspace", help="fetch live report from this workspace id first")
    ap.add_argument("--report", help="fetch this report id first")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    if a.workspace and a.report:
        os.makedirs(a.pbir_dir, exist_ok=True)
        _fetch_pbir(a.workspace, a.report, a.pbir_dir)
    signals = extract(a.pbir_dir)
    out = a.out or os.path.join(a.pbir_dir, "signals.json")
    json.dump(signals, open(out, "w", encoding="utf-8"), indent=2)
    nvis = sum(len(p["visuals"]) for p in signals["pages"])
    print(f"[extract-pbir] {len(signals['pages'])} page(s), {nvis} visual(s) -> {out}", file=sys.stderr)
    for p in signals["pages"]:
        for v in p["visuals"]:
            print(f"  {p['page_id']:>6} {v['visual_type']:>22} -> {v['sigma_kind']:<11} "
                  f"{ {k: vv for k, vv in v['bindings'].items()} }", file=sys.stderr)


if __name__ == "__main__":
    main()
