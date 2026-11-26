# Power BI Visualiser

A read-only explorer for Power BI semantic models and reports. It's a single HTML file with no install, no server and no internet connection needed. Files are parsed locally in the browser.

It can also propose **Databricks Unity Catalog metric views** from the model, for planning what to replicate in Databricks.

## Use it

**Option 1: open the viewer and drop files on it**

```sh
open viewer.html
```

Drag files or a PBIP project folder onto the window, or click **Open files…** (⌘O) / **Open PBIP folder…**.

**Option 2: bake files into a standalone HTML file you can share**

```sh
./pbi2html.py Sales.pbix --open                 # -> Sales.html
./pbi2html.py path/to/pbip-repo/ -o all.html    # every model/report in a folder
./pbi2html.py a.pbit b.pbix                     # several files, one viewer
```

## What it reads

| Input | Semantic model | Report |
|---|---|---|
| `.pbit` template | Full (DataModelSchema) | Yes |
| PBIP folder | Full (TMDL or `model.bim`) | Yes (PBIR or `report.json`) |
| `.bim`, `.tmdl` | Full | — |
| `.pbix` in the browser | Inferred from the fields the report uses | Yes |
| `.pbix` via `pbi2html.py` + `pip install pbixray` | Full, plus VertiPaq column sizes | Yes |

A `.pbix` stores its model as compressed VertiPaq, which a browser can't read. `pbi2html.py` uses [pbixray](https://pypi.org/project/pbixray/) to read the model metadata when it's installed.

## What you get

- **Model**: ER diagram using Power BI's own saved layouts (or an automatic one). Tables are coloured by role (fact, dimension, date, measure table, calculation group, parameter). Relationships show cardinality and filter direction, with inactive ones dashed and bi-directional ones in amber. Select a measure to see which tables and columns it touches.
- **Lineage**: for any object, where its data comes from and what uses it: data source → Power Query → table → column → measure → visual → page.
- **Report**: page wireframes showing each visual's type, title and field wells. Select a model object to outline every visual that uses it, directly or indirectly.
- **Databricks**: an inventory of the semantic elements to replicate, each with its Databricks target and a status:
  - **Auto**: translated automatically.
  - **Review**: translated, but an assumption was made.
  - **Manual**: needs hand translation; kept as a TODO.

  It also drafts one `CREATE VIEW … WITH METRICS` metric view per fact table:
  - joins from relationships, with nested snowflakes and role-playing joins for inactive relationships
  - dimensions from columns
  - measures translated from DAX
  - RLS roles proposed as UC row filters

  You can set the target catalog and schema, map table names to source objects, limit everything to what the report uses, and **Download .sql**.
- **Details panel**: DAX and M with clickable references (broken ones underlined in red), *Depends on* / *Used by* lists, report usage, partitions, format strings, statistics and annotations.
- **Model review**: unused measures and columns, broken references, bi-directional and many-to-many relationships, isolated tables, summed key columns, calculated columns and auto date/time tables.
- Search (`/`; Enter also searches inside DAX and M), pan and zoom, **Fit** (`f`), views `1`–`4`, `l` for the selection's lineage, double-click to re-centre lineage, and **Export SVG**.

## Estate view: many reports at once

Open several files or a whole folder (or `./pbi2html.py path/to/folder/`) and the viewer opens in **estate view**. The project dropdown switches between the estate and any single report.

- **Entities**: tables from every report grouped into business entities. Matching uses, in order:
  1. the **physical object** the table reads (database table, the tables inside native SQL, or a file and sheet)
  2. shared **physical columns**
  3. similar names *and* columns (`DimProduct` ≈ `Products`)

  Same-named tables with different sources stay separate and are labelled with their source.
- **Semantics**: measures compared by what they compute. Each DAX column reference is traced through Power Query renames, merges and SQL aliases to its physical column, and referenced measures are expanded inline. That separates:
  - **conflicting definitions**: same name, different logic. Each conflict says whether the formula itself differs or only a referenced measure does.
  - **synonyms**: same logic, different names
  - **consistent** measures

  It also lists **column synonyms**: one physical column surfaced under different names.
- **Provenance**: graph of source system → physical object → entity → report, for one entity, source or report, or the whole estate. Every column shows its physical origin, or the SQL, Power Query or DAX expression that derives it.

Provenance reads Power Query steps (`Sql.Database`, navigation, `[Query="…"]` / `Value.NativeQuery`, `RenameColumns`, `AddColumn`, merges and expands) and a lightweight SQL parser (aliases, joins, sub-queries, CTEs). For older .pbix files, `pbi2html.py` recovers the Power Query from the DataMashup package via pbixray.

### About the DAX → SQL translation

The translation is best effort, and every proposed metric view should be reviewed before it's run.

**Translated:**
- simple aggregations: `SUM`, `AVERAGE`, `MIN`, `MAX`, `COUNT`, `DISTINCTCOUNT`, `COUNTROWS`
- `SUMX`-style iterators over the fact table
- `DIVIDE`, `IF`, `SWITCH`, arithmetic, and `VAR` / `RETURN`
- references to other measures (as `MEASURE()`)
- `CALCULATE` with simple column filters (as `FILTER (WHERE …)`)
- calculated columns as dimension expressions

**Left as `TODO` comments** with the original DAX, so the YAML stays valid:
- time intelligence
- calculation groups
- `ALL` / `ALLSELECTED` filter modifiers
- `TOPN`
- measures that span fact tables

The generated SQL assumes the Power BI tables have been landed in Unity Catalog under the chosen `catalog.schema`, keeping the source column names.

## Files

| File | Purpose |
|---|---|
| `viewer.html` | The whole app |
| `pbi2html.py` | CLI that embeds files into a copy of `viewer.html` (optionally reading `.pbix` models with pbixray) |
| `samples/Contoso Retail/` | Example PBIP project (TMDL model + PBIR report) for testing |
