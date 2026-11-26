#!/usr/bin/env python3
"""Bake Power BI files into a single, self-contained HTML viewer.

The output is viewer.html with the files embedded, so it opens by
double-clicking and can be shared without the original files.

Inputs can be any mix of:
  .pbit                 template: full semantic model + report
  .pbix                 report, plus the full semantic model if `pbixray` is installed
  PBIP project folders  *.SemanticModel (TMDL or model.bim) and *.Report (PBIR or report.json)
  .bim / .tmdl files    semantic model only

Examples:
    ./pbi2html.py Sales.pbix --open               # -> Sales.html
    ./pbi2html.py path/to/pbip-repo/ -o all.html  # every model/report in a folder
    ./pbi2html.py a.pbit b.pbix                   # several files, one viewer

For .pbix files the semantic model lives in a compressed VertiPaq blob that the
browser can't read. With `pip install pbixray` this script reads its metadata
(tables, columns, DAX, Power Query, relationships, roles, column sizes) and embeds it.
Without pbixray the viewer still shows the report and the fields it uses.
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

VIEWER = Path(__file__).resolve().parent / "viewer.html"
PLACEHOLDER = re.compile(r'(<script type="application/json" id="embedded-files">)(.*?)(</script>)', re.S)
SKIP_DIR = re.compile(r"^(\.git|node_modules|\.pbi|StaticResources|CustomVisuals|RegisteredResources)$", re.I)


def decode(raw: bytes) -> str:
    if raw[:2] == b"\xff\xfe":
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw[:2] == b"\xfe\xff":
        return raw[2:].decode("utf-16-be", errors="replace")
    if len(raw) > 1 and raw[1] == 0 and raw[0] != 0:
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


def zip_want(name: str):
    n = name.replace("\\", "/")
    if re.fullmatch(r"DataModelSchema|DiagramLayout|Connections|Report/Layout", n, re.I):
        return True
    if re.match(r"Report/definition/.*\.json$", n, re.I) or re.fullmatch(r"Report/definition\.pbir", n, re.I):
        return True
    if re.fullmatch(r"DataModel", n, re.I):
        return "stub"
    return False


def interesting(rel: str) -> bool:
    low, base = rel.lower(), rel.lower().rsplit("/", 1)[-1]
    if re.search(r"\.(tmdl|bim|pbir|pbism|pbip)$", low):
        return True
    if base in {"diagramlayout.json", "report.json", "reportextensions.json", "datamodelschema", "diagramlayout", "layout", "connections"}:
        return True
    if re.search(r"(^|/)definition/.*\.json$", low):
        return True
    return "/" not in low and low.endswith(".json")


# --------------------------------------------------------------------------
# .pbix semantic model via pbixray
# --------------------------------------------------------------------------
DTYPE = {1: "automatic", 2: "string", 6: "int64", 8: "double", 9: "dateTime", 10: "decimal", 11: "boolean", 17: "binary", 19: "unknown", 20: "variant"}
SUMMARIZE = {1: "default", 2: "none", 3: "sum", 4: "min", 5: "max", 6: "count", 7: "average", 8: "distinctCount"}
PART_TYPE = {1: "query", 2: "calculated", 3: "none", 4: "m", 5: "entity", 6: "policyRange", 7: "calculationGroup", 8: "inferred", 9: "parquet"}
MODE = {0: "import", 1: "directQuery", 2: "default", 3: "push", 4: "dual", 5: "directLake"}
CARD = {1: "one", 2: "many"}
XFILTER = {1: "oneDirection", 2: "bothDirections", 3: "automatic"}
SECFILTER = {1: "oneDirection", 2: "bothDirections", 3: "none"}
JOINDATE = {1: "dateAndTime", 2: "datePartOnly"}
MODELPERM = {1: "none", 2: "read", 3: "readRefresh", 4: "refresh", 5: "administrator"}
METAPERM = {1: "default", 2: "none", 3: "read"}
COLTYPE = {1: "data", 2: "calculated", 3: "rowNumber", 4: "calculatedTableColumn"}
OBJ_MODEL, OBJ_TABLE, OBJ_COLUMN, OBJ_MEASURE, OBJ_EXPRESSION = 1, 3, 4, 8, 41


def clean(v):
    if v is None:
        return None
    try:
        import pandas as pd
        if pd.isna(v):
            return None
    except (TypeError, ValueError, ImportError):
        pass
    if isinstance(v, float):
        if math.isnan(v):
            return None
        if v.is_integer():
            return int(v)
    if hasattr(v, "item"):
        try:
            return v.item()
        except Exception:
            pass
    return v


def rows(db, table):
    try:
        df = db.query(f"SELECT * FROM [{table}]")
    except Exception:
        return []
    return [{k: clean(v) for k, v in r.items()} for r in df.to_dict("records")]


def prune(o):
    """Drop None / empty values so the JSON stays small."""
    if isinstance(o, dict):
        return {k: prune(v) for k, v in o.items() if v not in (None, "", [], {}) and prune(v) not in (None, "", [], {})}
    if isinstance(o, list):
        return [prune(x) for x in o]
    return o


def model_from_sqlite(m, db):
    # SystemFlags bit 1 marks internal storage tables (H$ attribute hierarchies, R$ relationships, U$ user hierarchies)
    T = {r["ID"]: r for r in rows(db, "Table") if not (int(r.get("SystemFlags") or 0) & 1) and not re.match(r"^[HRU]\$", r.get("Name") or "")}
    cols = rows(db, "Column")
    colname = {c["ID"]: (c.get("ExplicitName") or c.get("InferredName") or "") for c in cols}
    ann = {}
    for a in rows(db, "Annotation"):
        ann.setdefault((a.get("ObjectType"), a.get("ObjectID")), []).append({"name": a.get("Name"), "value": a.get("Value")})
    ext = {}
    for e in rows(db, "ExtendedProperty"):
        ext.setdefault((e.get("ObjectType"), e.get("ObjectID")), []).append({"name": e.get("Name"), "value": e.get("Value")})
    fsd = {r["ID"]: r.get("Expression") for r in rows(db, "FormatStringDefinition")}
    drd = {r["ID"]: r.get("Expression") for r in rows(db, "DetailRowsDefinition")}
    qgroups = {r["ID"]: r.get("Folder") for r in rows(db, "QueryGroup")}
    stats = {}
    try:
        for r in m.statistics.to_dict("records"):
            r = {k: clean(v) for k, v in r.items()}
            total = sum((r.get(k) or 0) for k in ("Dictionary", "HashIndex", "DataSize"))
            stats[(r["TableName"], r["ColumnName"])] = {"cardinality": r.get("Cardinality"), "dictionary": r.get("Dictionary"),
                                                        "dataSize": r.get("DataSize"), "hierarchy": r.get("HashIndex"), "total": total}
    except Exception:
        pass

    tables = {}
    for tid, t in T.items():
        tables[tid] = {"name": t["Name"], "description": t.get("Description"), "isHidden": bool(t.get("IsHidden")),
                       "isPrivate": bool(t.get("IsPrivate")), "dataCategory": t.get("DataCategory"),
                       "showAsVariationsOnly": bool(t.get("ShowAsVariationsOnly")),
                       "columns": [], "measures": [], "hierarchies": [], "partitions": [],
                       "annotations": ann.get((OBJ_TABLE, tid)), "extendedProperties": ext.get((OBJ_TABLE, tid))}
    for c in cols:
        t = tables.get(c.get("TableID"))
        if not t:
            continue
        ctype = COLTYPE.get(c.get("Type"), "data")
        if ctype == "rowNumber":
            continue
        dt = c.get("ExplicitDataType")
        if dt in (None, 1):
            dt = c.get("InferredDataType")
        name = colname[c["ID"]]
        t["columns"].append({
            "name": name, "type": ctype, "dataType": DTYPE.get(dt, ""), "expression": c.get("Expression") if ctype == "calculated" else None,
            "sourceColumn": c.get("SourceColumn"), "formatString": c.get("FormatString"), "displayFolder": c.get("DisplayFolder"),
            "isHidden": bool(c.get("IsHidden")), "isKey": bool(c.get("IsKey")), "isUnique": bool(c.get("IsUnique")),
            "summarizeBy": SUMMARIZE.get(c.get("SummarizeBy")), "dataCategory": c.get("DataCategory"), "description": c.get("Description"),
            "sortByColumn": colname.get(c.get("SortByColumnID")) if c.get("SortByColumnID") else None,
            "annotations": ann.get((OBJ_COLUMN, c["ID"])), "extendedProperties": ext.get((OBJ_COLUMN, c["ID"])),
            "statistics": stats.get((t["name"], name)),
        })
    for x in rows(db, "Measure"):
        t = tables.get(x.get("TableID"))
        if not t:
            continue
        t["measures"].append({
            "name": x["Name"], "expression": x.get("Expression"), "formatString": x.get("FormatString"), "displayFolder": x.get("DisplayFolder"),
            "isHidden": bool(x.get("IsHidden")), "description": x.get("Description"), "dataCategory": x.get("DataCategory"),
            "formatStringDefinition": {"expression": fsd.get(x.get("FormatStringDefinitionID"))} if fsd.get(x.get("FormatStringDefinitionID")) else None,
            "detailRowsDefinition": {"expression": drd.get(x.get("DetailRowsDefinitionID"))} if drd.get(x.get("DetailRowsDefinitionID")) else None,
            "kpi": {"present": True} if x.get("KPIID") else None, "annotations": ann.get((OBJ_MEASURE, x["ID"])),
        })
    H = {}
    for h in rows(db, "Hierarchy"):
        t = tables.get(h.get("TableID"))
        if not t:
            continue
        H[h["ID"]] = {"name": h["Name"], "isHidden": bool(h.get("IsHidden")), "displayFolder": h.get("DisplayFolder"), "description": h.get("Description"), "levels": []}
        t["hierarchies"].append(H[h["ID"]])
    for lv in rows(db, "Level"):
        h = H.get(lv.get("HierarchyID"))
        if h:
            h["levels"].append({"name": lv["Name"], "ordinal": lv.get("Ordinal"), "column": colname.get(lv.get("ColumnID"))})
    for p in rows(db, "Partition"):
        t = tables.get(p.get("TableID"))
        if not t:
            continue
        ptype = PART_TYPE.get(p.get("Type"), "m")
        src = {"type": ptype}
        if ptype in ("m", "calculated", "policyRange"):
            src["expression"] = p.get("QueryDefinition")
        elif ptype == "query":
            src["query"] = p.get("QueryDefinition")
        elif ptype == "entity":
            src["entityName"] = p.get("QueryDefinition")
        t["partitions"].append({"name": p["Name"], "mode": MODE.get(p.get("Mode"), "import"), "source": src, "queryGroup": qgroups.get(p.get("QueryGroupID"))})
    cgs = {}
    for g in rows(db, "CalculationGroup"):
        t = tables.get(g.get("TableID"))
        if t:
            t["calculationGroup"] = {"precedence": g.get("Precedence"), "description": g.get("Description"), "calculationItems": []}
            cgs[g["ID"]] = t["calculationGroup"]
    for ci in rows(db, "CalculationItem"):
        g = cgs.get(ci.get("CalculationGroupID"))
        if g:
            g["calculationItems"].append({"name": ci["Name"], "expression": ci.get("Expression"), "ordinal": ci.get("Ordinal"), "description": ci.get("Description"),
                                          "formatStringDefinition": {"expression": fsd.get(ci.get("FormatStringDefinitionID"))} if fsd.get(ci.get("FormatStringDefinitionID")) else None})
    rels = []
    colTable = {c["ID"]: c.get("TableID") for c in cols}
    for r in rows(db, "Relationship"):
        ft, tt = T.get(r.get("FromTableID") or colTable.get(r.get("FromColumnID"))), T.get(r.get("ToTableID") or colTable.get(r.get("ToColumnID")))
        if not ft or not tt:
            continue
        rels.append({"name": r.get("Name"), "fromTable": ft["Name"], "fromColumn": colname.get(r.get("FromColumnID")), "toTable": tt["Name"], "toColumn": colname.get(r.get("ToColumnID")),
                     "fromCardinality": CARD.get(r.get("FromCardinality"), "many"), "toCardinality": CARD.get(r.get("ToCardinality"), "one"),
                     "crossFilteringBehavior": XFILTER.get(r.get("CrossFilteringBehavior"), "oneDirection"), "isActive": bool(r.get("IsActive", 1)),
                     "securityFilteringBehavior": SECFILTER.get(r.get("SecurityFilteringBehavior")), "joinOnDateBehavior": JOINDATE.get(r.get("JoinOnDateBehavior")),
                     "relyOnReferentialIntegrity": bool(r.get("RelyOnReferentialIntegrity"))})
    roles = {}
    for r in rows(db, "Role"):
        roles[r["ID"]] = {"name": r["Name"], "description": r.get("Description"), "modelPermission": MODELPERM.get(r.get("ModelPermission"), "read"), "tablePermissions": [], "members": []}
    tp_by_id = {}
    for tp in rows(db, "TablePermission"):
        role, t = roles.get(tp.get("RoleID")), T.get(tp.get("TableID"))
        if role and t:
            perm = {"name": t["Name"], "filterExpression": tp.get("FilterExpression"), "metadataPermission": METAPERM.get(tp.get("MetadataPermission")), "columnPermissions": []}
            role["tablePermissions"].append(perm)
            tp_by_id[tp["ID"]] = perm
    for cp in rows(db, "ColumnPermission"):
        perm = tp_by_id.get(cp.get("TablePermissionID"))
        if perm:
            perm["columnPermissions"].append({"name": colname.get(cp.get("ColumnID")), "metadataPermission": METAPERM.get(cp.get("MetadataPermission"))})
    for rm in rows(db, "RoleMembership"):
        role = roles.get(rm.get("RoleID"))
        if role:
            role["members"].append({"memberName": rm.get("MemberName")})
    exprs = [{"name": e["Name"], "kind": "m", "expression": e.get("Expression"), "description": e.get("Description"), "queryGroup": qgroups.get(e.get("QueryGroupID")),
              "annotations": ann.get((OBJ_EXPRESSION, e["ID"]))} for e in rows(db, "Expression")]
    funcs = [{"name": f["Name"], "expression": f.get("Expression"), "description": f.get("Description")} for f in rows(db, "Function") if f.get("Name")]
    persp = {}
    for p in rows(db, "Perspective"):
        persp[p["ID"]] = {"name": p["Name"], "description": p.get("Description"), "tables": []}
    ptab = {}
    for pt in rows(db, "PerspectiveTable"):
        p, t = persp.get(pt.get("PerspectiveID")), T.get(pt.get("TableID"))
        if p and t:
            ptab[pt["ID"]] = {"name": t["Name"], "includeAll": bool(pt.get("IncludeAll")), "columns": [], "measures": [], "hierarchies": []}
            p["tables"].append(ptab[pt["ID"]])
    mname = {x["ID"]: x["Name"] for x in rows(db, "Measure")}
    for pc in rows(db, "PerspectiveColumn"):
        if pc.get("PerspectiveTableID") in ptab:
            ptab[pc["PerspectiveTableID"]]["columns"].append({"name": colname.get(pc.get("ColumnID"))})
    for pm in rows(db, "PerspectiveMeasure"):
        if pm.get("PerspectiveTableID") in ptab:
            ptab[pm["PerspectiveTableID"]]["measures"].append({"name": mname.get(pm.get("MeasureID"))})
    # Older .pbix files keep Power Query in the DataMashup package; their partitions
    # only hold a stub like  SELECT * FROM [Sales].  Swap in the real M where we can.
    try:
        mq = {r["Name"]: clean(r.get("Expression")) for r in m.mashup_queries.to_dict("records") if r.get("Name")}
    except Exception:
        mq = {}
    if mq:
        used = set()
        for t in tables.values():
            for part in t["partitions"]:
                src = part["source"]
                q = src.get("query") or src.get("expression") or ""
                hit = re.fullmatch(r"\s*SELECT\s+\*\s+FROM\s+\[(.+)\]\s*", q or "", re.I | re.S)
                if src.get("type") in ("query", "m") and hit and mq.get(hit.group(1)):
                    part["source"] = {"type": "m", "expression": mq[hit.group(1)]}
                    used.add(hit.group(1))
        known = {e["name"] for e in exprs}
        for name, expr in mq.items():
            if name not in used and name not in known and expr:
                exprs.append({"name": name, "kind": "m", "expression": expr})
    model_row = (rows(db, "Model") or [{}])[0]
    cultures = [{"name": c["Name"]} for c in rows(db, "Culture")]
    sources = [{"name": d["Name"], "type": d.get("Type"), "connectionString": d.get("ConnectionString")} for d in rows(db, "DataSource")]
    model = {
        "name": model_row.get("Name"), "culture": model_row.get("Culture"), "description": model_row.get("Description"),
        "discourageImplicitMeasures": bool(model_row.get("DiscourageImplicitMeasures")), "defaultMode": MODE.get(model_row.get("DefaultMode")),
        "tables": list(tables.values()), "relationships": rels, "roles": list(roles.values()), "expressions": exprs, "functions": funcs,
        "perspectives": list(persp.values()), "cultures": cultures, "dataSources": sources, "annotations": ann.get((OBJ_MODEL, model_row.get("ID", 1))),
    }
    return model


def model_from_wrappers(m):
    """Fallback for older .pbix files where pbixray reads XML metadata instead of SQLite."""
    tables = {}
    def tbl(n):
        return tables.setdefault(n, {"name": n, "columns": [], "measures": [], "partitions": []})
    pdt = {"string": "string", "Int64": "int64", "int64": "int64", "float64": "double", "datetime64[ns]": "dateTime", "bool": "boolean", "decimal": "decimal"}
    for r in m.schema.to_dict("records"):
        tbl(r["TableName"])["columns"].append({"name": r["ColumnName"], "dataType": pdt.get(str(r.get("PandasDataType")), "")})
    for r in m.dax_columns.to_dict("records"):
        t = tbl(r["TableName"])
        c = next((c for c in t["columns"] if c["name"] == r["ColumnName"]), None)
        if not c:
            c = {"name": r["ColumnName"]}
            t["columns"].append(c)
        c.update({"type": "calculated", "expression": r.get("Expression")})
    for r in m.dax_measures.to_dict("records"):
        r = {k: clean(v) for k, v in r.items()}
        tbl(r["TableName"])["measures"].append({"name": r["Name"], "expression": r.get("Expression"), "displayFolder": r.get("DisplayFolder"), "description": r.get("Description")})
    for r in m.power_query.to_dict("records"):
        tbl(r["TableName"])["partitions"].append({"name": r["TableName"], "source": {"type": "m", "expression": r.get("Expression")}})
    for r in m.dax_tables.to_dict("records"):
        tbl(r["TableName"])["partitions"].append({"name": r["TableName"], "source": {"type": "calculated", "expression": r.get("Expression")}})
    rels = []
    for r in m.relationships.to_dict("records"):
        r = {k: clean(v) for k, v in r.items()}
        card = str(r.get("Cardinality") or "M:1")
        rels.append({"fromTable": r["FromTableName"], "fromColumn": r["FromColumnName"], "toTable": r["ToTableName"], "toColumn": r["ToColumnName"],
                     "isActive": bool(r.get("IsActive", 1)), "fromCardinality": "many" if card.startswith("M") else "one", "toCardinality": "many" if card.endswith("M") else "one",
                     "crossFilteringBehavior": "bothDirections" if str(r.get("CrossFilteringBehavior")).lower().startswith("both") else "oneDirection"})
    exprs = [{"name": r["ParameterName"], "kind": "m", "expression": r.get("Expression")} for r in m.m_parameters.to_dict("records")] if len(m.m_parameters) else []
    return {"tables": list(tables.values()), "relationships": rels, "expressions": exprs}


def pbix_model(path: Path):
    try:
        from pbixray import PBIXRay
    except ImportError:
        return None, "pbixray is not installed (pip install pbixray)"
    try:
        m = PBIXRay(str(path))
    except Exception as e:
        return None, f"pbixray couldn't read the model: {e}"
    try:
        db = getattr(getattr(getattr(m, "_metadata", None), "source", None), "_db", None)
        model = model_from_sqlite(m, db) if db is not None and hasattr(db, "query") else model_from_wrappers(m)
    except Exception as e:
        try:
            model = model_from_wrappers(m)
        except Exception as e2:
            return None, f"pbixray couldn't read the model: {e}; {e2}"
    try:
        import importlib.metadata as md
        ver = md.version("pbixray")
    except Exception:
        ver = ""
    size = None
    try:
        size = int(m.size)
    except Exception:
        pass
    try:
        m.close()
    except Exception:
        pass
    return prune({"name": path.stem, "x_pbixray": {"version": ver, "size": size}, "model": model}), None


# --------------------------------------------------------------------------
# Collecting inputs
# --------------------------------------------------------------------------
def zip_bundle(path: Path, use_pbixray: bool):
    files, has_model, has_schema = [], False, False
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            w = zip_want(info.filename)
            if not w:
                continue
            if w == "stub":
                has_model = True
                files.append({"path": info.filename, "text": "", "size": info.file_size})
                continue
            if info.filename.lower() == "datamodelschema":
                has_schema = True
            files.append({"path": info.filename, "text": decode(z.read(info))})
    note = None
    if has_model and not has_schema and use_pbixray:
        model, err = pbix_model(path)
        if model:
            files = [f for f in files if f["path"].lower() != "datamodel"]
            files.append({"path": "DataModelSchema", "text": json.dumps(model, ensure_ascii=False)})
            note = "semantic model read with pbixray"
        else:
            note = f"report only: {err}"
    elif has_model and not has_schema:
        note = "report only (--no-pbixray)"
    return {"name": path.name, "kind": "zip", "files": files}, note


def folder_bundles(root: Path, use_pbixray: bool):
    bundles, notes, files = [], [], []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not SKIP_DIR.match(d)]
        for fn in filenames:
            p = Path(dirpath) / fn
            rel = p.relative_to(root.parent).as_posix()
            if p.suffix.lower() in (".pbix", ".pbit"):
                b, note = zip_bundle(p, use_pbixray)
                b["path"] = p.relative_to(root).parent.as_posix().strip(".")
                bundles.append(b)
                notes.append((p, note))
            elif interesting(rel) and p.stat().st_size < 300e6:
                files.append({"path": rel, "text": decode(p.read_bytes())})
    if files:
        bundles.insert(0, {"name": root.name, "kind": "folder", "files": files})
        notes.insert(0, (root, f"{len(files)} project files"))
    return bundles, notes


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help=".pbix/.pbit/.bim/.tmdl files and/or PBIP folders")
    ap.add_argument("-o", "--output", help="output HTML path (default: <name>.html or powerbi.html)")
    ap.add_argument("--open", action="store_true", help="open the result in the default browser")
    ap.add_argument("--no-pbixray", action="store_true", help="don't try to read .pbix semantic models with pbixray")
    args = ap.parse_args()

    bundles, notes, loose = [], [], []
    for item in args.inputs:
        p = Path(item).expanduser()
        if p.is_dir():
            b, n = folder_bundles(p.resolve(), not args.no_pbixray)
            bundles += b
            notes += n
        elif p.is_file() and p.suffix.lower() in (".pbix", ".pbit"):
            b, note = zip_bundle(p, not args.no_pbixray)
            bundles.append(b)
            notes.append((p, note))
        elif p.is_file():
            loose.append({"path": p.name, "text": decode(p.read_bytes())})
            notes.append((p, None))
        else:
            sys.exit(f"error: {item} not found")
    if loose:
        bundles.append({"name": loose[0]["path"] if len(loose) == 1 else "Files", "kind": "loose", "files": loose})
    if not bundles:
        sys.exit("error: no Power BI files found")

    viewer = VIEWER.read_text(encoding="utf-8")
    if not PLACEHOLDER.search(viewer):
        sys.exit(f"error: embed placeholder not found in {VIEWER}")
    # Escape "</" so file content can never close the <script> block early.
    data = json.dumps(bundles, ensure_ascii=False).replace("</", "<\\/")
    html = PLACEHOLDER.sub(lambda m: m.group(1) + data + m.group(3), viewer, count=1)

    first = Path(args.inputs[0]).expanduser()
    out = Path(args.output) if args.output else (
        Path.cwd() / (first.stem + ".html") if len(args.inputs) == 1 else Path.cwd() / "powerbi.html")
    out.write_text(html, encoding="utf-8")
    for p, note in notes:
        print(f"  {p.name}{': ' + note if note else ''}")
    print(f"Wrote {out} ({len(html) / 1e6:.1f} MB)")
    if args.open:
        subprocess.run(["open", str(out)], check=False)


if __name__ == "__main__":
    main()
