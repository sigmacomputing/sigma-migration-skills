# Relationships

Relationships are pre-defined joins added to the `relationships` array of a table element. They let workbook authors create cross-table analyses without defining joins themselves — the join logic is encoded in the data model.

```json
"relationships": [
  {
    "id": "rel-orders-customers",
    "targetElementId": "<id-of-target-table-element>",
    "keys": [
      {
        "sourceColumnId": "<column-id-in-this-table>",
        "targetColumnId": "<column-id-in-target-table>"
      }
    ],
    "name": "Orders → Customers"
  }
]
```

Use the table element `id` values (e.g., `"table-1"`, `"table-2"`) for `targetElementId`. The target may sit on another
page of the same model (live-verified 2026-11: relationships across pages are accepted and paths through them work).

Relationships work on derived, join and union elements read at row level (a union of grouping legs with a relationship to
each dimension reaches every attribute of those dimensions). They do not apply at a grouping level: relate a row element
whose source is the grouping. A relationship joins at query time, so a dimension attribute added later reaches every element
that relates to it; a `Lookup()` column instead copies the value (frozen into a materialization).

## Relationship schema

| Field | Type | Required | Notes |
|---|---|---|---|
| `id` | string | yes | |
| `targetElementId` | string | yes | `id` of the related table element on the same page |
| `keys` | array | yes | One or more column pairs defining the join condition |
| `name` | string | no | Display name for the relationship |
| `description` | string | no | |

Each key in `keys`:
- `sourceColumnId` — column ID in this table
- `targetColumnId` — column ID in the target table
