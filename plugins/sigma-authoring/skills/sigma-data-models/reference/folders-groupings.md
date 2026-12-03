# Folders, Groupings, Order, and Sort

These properties are all set on the table element alongside `columns` and `metrics`.

## Folders

Group columns into visual folders using the `folders` array. Reference the folder `id` in the `order` array to position the folder in the column list.

```json
"folders": [
  {
    "id": "folder-dates",
    "name": "Date Fields",
    "items": [
      "<col-id-order-date>",
      "<col-id-ship-date>"
    ]
  },
  {
    "id": "folder-financials",
    "name": "Financials",
    "items": [
      "<col-id-price>",
      "<col-id-cost>",
      "col-profit"
    ]
  }
]
```

**Folder schema:** `id` (required), `name` (required), `items`? (array of column IDs and/or nested folder IDs)

## Groupings

Groupings define default group-by behavior on the table element.

```json
"groupings": [
  {
    "id": "grouping-1",
    "groupBy": [
      "<column-id>"
    ],
    "calculations": [
      "<calculation-column-id>"
    ]
  }
]
```

**Grouping schema:** `id` (required), `groupBy`? (array of column or folder IDs), `calculations`? (array of calculation column IDs)

Behavior (live-verified 2026-11):

- One level may group by several columns (`"groupBy": ["<region>", "<day>"]`); several levels nest, outermost first.
  Window calculations (`CumulativeSum`, `MovingSum`, `DateLookback`) restart per OUTER level only.
- A calculation may reference another calculation of the same level (`CumulativeSum([Sales Amount])`).
- **Row or group?** A reader (a workbook element, or a source without `groupingId`) reads a grouped element at ROW level
  when any of its columns is in no grouping (neither a `groupBy` key nor a calculation): every row repeats its group's
  calculations, so a `Sum` over them multiplies. Keep every column of a summary in a grouping, or read the grouping as a
  source leg with `groupingId`.
- Relationships on a grouped element do not apply at the grouping level. Put a row element over the grouping (source
  `{"kind": "table", "elementId": ..., "groupingId": ...}`) and add the relationships there.

## Column order

The `order` array sets the display sequence of columns and folders. Items not listed appear after the listed ones. Summary columns are excluded from `order`.

```json
"order": [
  "folder-dates",
  "<col-id-1>",
  "<col-id-2>",
  "folder-financials"
]
```

## Sort

The `sort` array sets the default sort order on the table element.

```json
"sort": [
  {
    "columnId": "<col-id>",
    "direction": "descending",
    "nulls": "last"
  }
]
```

**`direction` values:** `"ascending"`, `"descending"`

**`nulls` values:** `"first"`, `"last"`, `"connection-default"`
