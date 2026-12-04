# Source Types

The `source` property of a table element defines where the data comes from. Replace the entire `source` object with the appropriate type for your use case.

## Connection kinds

Every `connectionId` used below refers to a **warehouse connection** (`/v2/connections` — Snowflake, BigQuery, Databricks, etc.). This is what every converter and every example in this file assumes.

Sigma also has a separate, newer Beta connection kind: **`api-connectors`** (`/v2/api-connectors`, paired with `/v2/api-credentials`), for defining a call to an external REST API — method, URL, headers, path/query/body params, auth via an `authId` — as a first-class Sigma object, primarily for the workbook **Call API** action. It is a distinct resource from `/v2/connections` and is **not** a `source.kind` value for a data-model table element; no current converter or skill wires a table `source` to an API connector. Treat this as a new capability, not yet used by any converter — document its existence, don't build against it unless a future migration target specifically needs a REST API as a data source.

```json
// POST /v2/api-connectors — minimal create body
{
  "name": "My API",
  "params": {
    "method": "GET",
    "url": "https://api.example.com/v1/resource",
    "headers": [], "pathParams": [], "queryParams": [],
    "body": ""
  },
  "authId": "<apiCredentialId from /v2/api-credentials>"
}
```

(Live-verified 2026-08-03: `GET /v2/api-connectors` and `GET /v2/api-credentials` both return `200` with a list shape against this org — `api-credentials` already has real entries from MCP tool auth, `api-connectors` was empty. The `POST` create bodies for both — including the `credential` object's seven `authMethod` variants (`basic`, `bearer`, `apiKey`, `oAuthClientCredentials`, `oAuthAuthorizationCode`, `oAuthPasswordCredentials`, `awsSigV4`) on `api-credentials` — are cited from the OpenAPI schema only; creating a connector/credential end-to-end needs a real external API to point at, which wasn't exercised here.)

### `dbtArtifacts` — dbt metadata enrichment (Beta, not used by any current skill)

`POST /v2/connections/{connectionId}/dbtArtifacts` accepts a multipart `tar.gz` of a dbt project's `target/` directory (`manifest.json`, `catalog.json`, `run_results.json`) and pushes dbt-sourced column descriptions/lineage onto that Sigma connection object. This is a potential enrichment step for a future dbt-aware conversion — e.g., carrying dbt column descriptions through into a Sigma data model — but no current skill or converter calls it.

Note it's effectively one-way: the spec exposes only the `POST`, with no paired `GET`/`DELETE` to inspect or clear what's been pushed. Confirm a connection isn't shared with other automation or teammates before pushing onto it. (Schema-only citation, not exercised live in this task — the only connection on hand was a shared, multi-consumer one, and there was no real dbt project artifact bundle available to test with.)

## warehouse-table (default)

Direct connection to a warehouse table.

```json
"source": {
  "kind": "warehouse-table",
  "connectionId": "<YOUR_CONNECTION_ID>",
  "path": ["<YOUR_DATABASE>", "<YOUR_SCHEMA>", "<YOUR_TABLE_NAME>"]
}
```

## Custom SQL

Run a raw SQL query against a connection. Columns then reference `[Custom SQL/<Column Name>]` in their formulas.

```json
"source": {
  "kind": "sql",
  "connectionId": "<YOUR_CONNECTION_ID>",
  "statement": "SELECT order_id, customer_id, SUM(price) AS REVENUE FROM orders GROUP BY 1, 2"
}
```

> **Column naming:** The formula prefix `[Custom SQL/...]` must match the **exact output column name** from the SQL query. For Snowflake (the most common warehouse), unquoted column names and aliases are returned in UPPERCASE — e.g., `SUM(price) AS revenue` becomes `[Custom SQL/REVENUE]`. Use double-quoted aliases (e.g., `AS "revenue"`) if you need mixed-case or lowercase column names.

> **A `sql` source runs directly against the connection — so it skips the warehouse-table catalog sync.** A `warehouse-table` source resolves through Sigma's cached table catalog, so a **freshly created** warehouse table (just `CREATE`d / loaded) often fails to POST with `Source not found` until the connection is re-synced (and the conn role has `SELECT`). A `sql` source has no such dependency: Sigma executes the `statement` live, so a `sql` element referencing a brand-new table resolves immediately (the role still needs `SELECT`). Handy when landing new tables and building the model in the same pass — and for joins/aggregations you'd otherwise model as relationships, authored once as the SQL `statement`. (Live-verified 2026-06-26 building a data model over a just-loaded schema.)

## Join

Combine two table elements using a join. Both source tables must be defined as separate elements on the same page and referenced by their element `id`.

```json
"source": {
  "kind": "join",
  "joins": [
    {
      "left":  { "kind": "table", "elementId": "<left-table-element-id>" },
      "right": { "kind": "table", "elementId": "<right-table-element-id>" },
      "columns": [
        { "left": "[<Left Join Column>]", "right": "[<Right Join Column>]" }
      ],
      "joinType": "inner"
    }
  ],
  "primarySource": { "kind": "table", "elementId": "<primary-table-element-id>" }
}
```

**`joinType` values:** `"inner"`, `"left-outer"`, `"right-outer"`, `"full-outer"`, `"lookup"`

**Join column `op`** (optional, defaults to `=`): `"="`, `"!="`, `"<"`, `"<="`, `">"`, `">="`, `"is-distinct-from"`, `"within"`, `"intersects"`

To use a non-equality join condition, add `"op": "<value>"` alongside `"left"` and `"right"` in a join column object. A key
reads `left <op> right`, each side a formula over its own leg: `{"left": "DateAdd(\"day\", -27, [Date])", "right": "[Day]", "op": "<="}`
means the left leg's `Date` minus 27 days is at most the right leg's `Day`.

### Join legs, keys and patterns (live-verified 2026-11-24)

**Legs.** `left` / `right` / `primarySource` each take one of:

| Leg | Shape | Reads |
|---|---|---|
| element | `{"kind": "table", "elementId": "<id>"}` | the element's rows |
| grouping | `{"kind": "table", "elementId": "<id>", "groupingId": "<grouping id>"}` | one row per group of that grouping level |
| warehouse table | `{"kind": "warehouse-table", "connectionId": "...", "path": [...]}` | the table |
| another data model | `{"kind": "data-model", "dataModelId": "<id>", "elementId": "<id>"}` | that model's element |

Column formulas of the join element name each leg by its element name (`[Daily Totals/Units]`), a grouping leg included.

**Keys.** A key side may be a column (`"[Day]"`), a formula (`"Coalesce(Text([Region]), \"(Blank)\")"` makes NULL match NULL),
a literal, or a range (`op` other than `=`). Patterns that matched warehouse SQL on every row:

| Need | Join |
|---|---|
| Put one value on every row (an anchor such as the latest date) | right leg = a one-row grouping (`groupBy` a constant column `One` = `1`, calculation `Max([Fact/DateKey])`); key `{"left": "1", "right": "[One]"}` (a cross join) |
| Every day x every value of a column (a dense spine) | the same constant key between a grouping of the values and the Date element |
| A trailing N-day window | Date element LEFT JOIN a daily grouping on `{"left": "[Date]", "right": "[Day]", "op": ">="}` and `{"left": "DateAdd(\"day\", -(N-1), [Date])", "right": "[Day]", "op": "<="}`, then `Sum` per day. Do not use `MovingSum` over the daily grouping: it counts rows, not days |
| The same window sliced by a column (region) | group the daily totals by (region, day); join from a spine of (distinct regions x Date, constant key) with the two range keys plus `Coalesce(Text([Region]), "(Blank)")` on both sides. Every region keeps a row every day, so with a region picked the latest day in scope is still the last date (an empty window reads blank). Joined from the Date element instead, a pick drops the days without that region's sales and the window ends on its last sale. Read at row level, a workbook filter on the region applies before the sum |
| Bucket by a range | `{"left": "[Days of Cover]", "right": "[Min Days]", "op": ">="}` and `{"left": "[Days of Cover]", "right": "[Max Days]", "op": "<"}` |


**Column formulas in the join element** reference each source element by its `name` field, using `[ElementName/Column Name]`. Use the primary/left element name for columns from that table and the right element name for columns from the joined table. If a column name appears in both, qualify it to disambiguate:

```json
{
  "id": "table-orders-with-customers",
  "kind": "table",
  "name": "Orders with Customers",
  "source": { "kind": "join", "..." : "..." },
  "columns": [
    { "id": "col-order-id",  "formula": "[Orders/Order Id]",   "name": "Order Id" },
    { "id": "col-revenue",   "formula": "[Orders/Revenue]",    "name": "Revenue" },
    { "id": "col-cust-name", "formula": "[Customers/Name]",    "name": "Customer Name" },
    { "id": "col-city",      "formula": "[Customers/City]",    "name": "City" }
  ]
}
```

## Union

Stack rows from multiple sources. `sourceColumns` accepts `null` for columns absent in a given source.

```json
{
  "id": "table-union",
  "kind": "table",
  "source": {
    "kind": "union",
    "sources": [
      { "kind": "table", "elementId": "<element-id-of-source-1>" },
      { "kind": "table", "elementId": "<element-id-of-source-2>" }
    ],
    "matches": [
      { "outputColumnName": "Column A", "sourceColumns": ["[Column A]", "[Column A]"] },
      { "outputColumnName": "Column B", "sourceColumns": ["[Column B]", null] }
    ]
  },
  "columns": [
    { "id": "col-a", "formula": "[Union of 2 Sources/Column A]", "name": "Column A" },
    { "id": "col-b", "formula": "[Union of 2 Sources/Column B]", "name": "Column B" }
  ]
}
```

**Union element `columns` and naming:** The union element's `columns` array uses a self-referential formula prefix. The API auto-generates this prefix as `"Union of N Sources"` where N is the number of sources in the `sources` array (e.g. 2 sources → `"Union of 2 Sources"`, 3 sources → `"Union of 3 Sources"`).

> **Naming a union element.** A union element may carry any `name` as long as its column formulas keep the generated
> `[Union of N Sources/<column>]` prefix (live-verified 2026-11-24: a named union of two grouping legs, with relationships
> and a metric on it, matched warehouse SQL). Self-references by the element's own name are what fail validation.
> Union sources may be grouping legs (`{"kind": "table", "elementId": ..., "groupingId": ...}`); unions of 4 to 6 sources work.
> Relationships and metrics on a union element work (it is read at row level).

**Use `elementId`-based sources, not direct `warehouse-table` sources.** Direct `warehouse-table` entries in `sources` work for simple column names but fail for columns containing `/` or `-`. Always define intermediate warehouse-table elements and reference them by `elementId`.

**`sourceColumns` reference format:** Each entry is a bare `[Column Name]` resolved within that source element's own column set — use the `name` field of each column in the source element's `columns` array, NOT the raw warehouse column name.

> **`sourceColumns` and special characters:** `sourceColumns` entries are resolved by column name within the source element's own column set, not re-parsed as a Sigma formula expression. Always use the `name` field value of the column in the source element — not the raw warehouse name. With friendly names ON, a warehouse column `Sub-Category` will have `name: "Sub Category"` (space), so reference it as `"[Sub Category]"`. With a SQL source that aliases it as `"Sub-Category"`, the `name` is `Sub-Category` and you reference it as `"[Sub-Category]"`.

- **Warehouse-table source elements:** Sigma normalizes ALL_CAPS single-word names to title case (`SALES` → `Sales`, `REGION` → `Region`), and splits ALL_CAPS underscore-delimited names on `_`, title-casing each part (`CUSTOMER_ID` → `Customer Id`, `FIRST_NAME` → `First Name`). Digits are preserved in place: `PHONE1` → `Phone1`, `STORE_2` → `Store 2`. Mixed-case quoted identifiers resolve as-is (`Order ID` → `Order ID`, `Last Updated` → `Last Updated`).
- **SQL source elements:** The column name is exactly what the SQL outputs (your alias) — no normalization. `SELECT SEGMENT AS "Segment"` produces `[Segment]`; `SELECT "Order ID"` produces `[Order ID]`.

**Example:** A warehouse-table source element on Snowflake's `CUSTOMER_ID`, `FIRST_NAME`, `SALES` columns would be referenced in `sourceColumns` as `"[Customer Id]"`, `"[First Name]"`, `"[Sales]"`.

**Column name casing in `sourceColumns`:** (See normalization rules above.) When in doubt, use the name exactly as returned by `/v2/connections/tables/{tableId}/columns` but convert any fully-uppercase name to title case.

**Column names containing `/`:** How `/` is handled depends on whether **friendly names** are enabled for the org.

- **Friendly names ON (default for most orgs):** Sigma automatically replaces `/` **and** `-` with a space when the column is materialized into an element. `Country/Region` → `Country Region`; `Sub-Category` → `Sub Category`. Reference them with the space form in both column formulas and `sourceColumns` — no SQL workaround needed. This is the most common case.

- **Friendly names OFF:** The `/` is a hard blocker — the Sigma formula engine parses it as a path separator, so there is no formula syntax that can reference such a column at runtime. The only working solution is a `sql` source that aliases the column to a slash-free name:

```json
"source": {
  "kind": "sql",
  "connectionId": "<YOUR_CONNECTION_ID>",
  "statement": "SELECT *, \"Country/Region\" AS \"Country Region\" FROM <DB>.<SCHEMA>.<TABLE>"
}
```

Then define the column using `"formula": "[Custom SQL/Country Region]"` and reference `"[Country Region]"` in `sourceColumns`.

> **Prefer explicit SELECT over `SELECT *`** when using SQL to rename a slash column, to avoid both the original and aliased name appearing as columns. List every column explicitly, aliasing just the problem one.

**Practical guidance:** When building a spec for an org you don't control, assume friendly names are ON unless the user tells you otherwise — use direct warehouse-table elements and reference the column with the `/` replaced by a space.

**Column names containing `-`:** With **friendly names ON** (default), hyphens are automatically replaced with spaces — the same behavior as `/`. A warehouse column named `Sub-Category` materializes as `Sub Category` inside the element. Use `"formula": "[TABLE_NAME/Sub Category]"` and `"name": "Sub Category"`. Reference it as `[Sub Category]` in `sourceColumns`.

With **friendly names OFF**, a hyphen is a hard blocker in formula expressions (treated as subtraction). Use a `sql` source with a double-quoted alias: `"Sub-Category" AS "Sub-Category"` preserves the hyphen cleanly. Then `"formula": "[Custom SQL/Sub-Category]"` and reference as `[Sub-Category]` in `sourceColumns`.

**Other special characters (`%`, `(`, `)`, `#`, `@`):** These have no special meaning in Sigma formula syntax and can appear in column names without issues. `[Profitability (in %)]` is a valid formula reference.

## Reading Sigma elements in Custom SQL: `sigma_element()`

A data model Custom SQL statement can read another element of the same model: `SELECT ... FROM sigma_element('Daily Totals')`.

- The argument is the element's **display name** in single quotes, title-only and case-sensitive; there is no id form.
  Renaming the element breaks every reference unless each statement is rewritten in the same PUT.
- It only resolves on a **PUT** after the model exists: in the creating `POST /v2/dataModels/spec` it returns
  `404 ENOENT "No matching record"`. POST the model without the element, then GET the spec, append it and PUT.
- On a grouped element it reads the **ungrouped rows** (the grouping is not applied). Point it at a row element whose source
  is the grouping (`{"kind": "table", "elementId": ..., "groupingId": ...}`) to read one row per group.
- The element materializes like any Custom SQL element (live-verified 2026-11).

Prefer joins, unions and groupings: they keep each table's SQL in one element, so a change reaches every element built on it.
Use `sigma_element()` only for a step with no native form, and never paste a table's SQL into a summary.

## Transpose — column-to-row

Merge multiple columns into key/value pairs (unpivot).

```json
"source": {
  "kind": "transpose",
  "source": { "kind": "warehouse-table", "connectionId": "<YOUR_CONNECTION_ID>", "path": ["<DB>", "<SCHEMA>", "<TABLE>"] },
  "direction": "column-to-row",
  "columnsToMerge": ["Column A", "Column B", "Column C"],
  "columnLabelForMergedColumns": "Event Type",
  "columnLabelForValues": "Event Time"
}
```

## Transpose — row-to-column

Pivot row values into column headers.

```json
"source": {
  "kind": "transpose",
  "source": { "kind": "warehouse-table", "connectionId": "<YOUR_CONNECTION_ID>", "path": ["<DB>", "<SCHEMA>", "<TABLE>"] },
  "direction": "row-to-column",
  "columnToTranspose": "<column-id-whose-values-become-headers>",
  "valueColumn": "<column-id-for-cell-values>",
  "outputColumns": ["Value A", "Value B", "Value C"],
  "aggregate": "sum"
}
```

**Row-to-column `aggregate` values:** `"min"`, `"max"`, `"count"`, `"count-if"`, `"count-distinct"`, `"sum"`, `"avg"`, `"median"`
