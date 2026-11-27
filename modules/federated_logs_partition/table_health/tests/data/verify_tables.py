"""Independent check of the generated tables. Usage: python -I verify_tables.py TABLES_DIR"""
import json, os, sys
import pyarrow.parquet as pq
from pyiceberg.catalog.sql import SqlCatalog

root = os.path.abspath(sys.argv[1])
cat = SqlCatalog("local", uri=f"sqlite:///{root}/catalog.db", warehouse=f"file://{root}/warehouse")
ok = True
def check(name, cond, detail=""):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))

def T(n): return cat.load_table(f"fed_logs_test.{n}")
def local(p): return p.replace("file://", "")
def files(t):
    d = t.inspect.data_files().to_pydict()
    return list(zip(d["file_path"], d["file_size_in_bytes"], d["record_count"]))

# duplicates: a scan counts the duplicated rows more than once
for n, extra in [("dup_separate_manifests", 3), ("dup_merged_manifest", 3)]:
    t = T(n); f = files(t)
    distinct = {p: r for p, _, r in f}
    scan = t.scan().to_arrow().num_rows
    check(f"{n}: scan rows > distinct rows", scan > sum(distinct.values()), f"scan={scan} distinct={sum(distinct.values())}")
    check(f"{n}: {extra} extra refs", len(f) - len(distinct) == extra)
t = T("dup_merged_manifest")
check("dup_merged_manifest: the 3 copies sit in ONE manifest", len(t.current_snapshot().manifests(t.io)) == 2,
      "1 manifest for the 40 files + 1 for the 3 copies")
t = T("dup_inconsistent"); recs = {}
for p, _, r in files(t): recs.setdefault(p, set()).add(r)
check("dup_inconsistent: one path with 2 different row counts", sorted(len(v) for v in recs.values())[-1] == 2)
t = T("dup_over_cap"); f = files(t)
check("dup_over_cap: extra refs > 10%", (len(f) - len({p for p,_,_ in f})) / len(f) > 0.10)

# healthy: no settled hour has >=10 small pcg- files, but compacted hours exist and late files exist
t = T("healthy"); by = {}
d = t.inspect.data_files().to_pydict()
for p, s, part in zip(d["file_path"], d["file_size_in_bytes"], d["partition"]):
    by.setdefault(str(part["ts_hour"]), []).append(s)
settled = {h: v for h, v in by.items() if len(v) <= 4}  # settled hours have 4 files, recent ones 6
check("healthy: scan works", t.scan().to_arrow().num_rows > 0)
check("healthy: every settled hour has 1 big compacted file", all(max(v) > 1_500_000 for v in settled.values()),
      f"{len(settled)} settled hours, biggest={max(max(v) for v in settled.values()):,}B")
check("healthy: settled hours hold <10 small files", all(sum(1 for s in v if s < 1_000_000) < 10 for v in by.values()))

# settled_small: 14 pcg- small files in each of 4 hours, plus non-pcg files that must not be counted
t = T("settled_small_files"); d = t.inspect.data_files().to_pydict(); small = {}
for p, s, part in zip(d["file_path"], d["file_size_in_bytes"], d["partition"]):
    if os.path.basename(p).startswith("pcg-") and s < 1_000_000: small[str(part["ts_hour"])] = small.get(str(part["ts_hour"]), 0) + 1
check("settled_small_files: 14 pcg- small files in 4 hours", sorted(small.values()) == [14]*4, str(sorted(small.values())))

# type mismatch: physical type differs from table type in exactly the victim files
for n, expect_bad in [("type_mismatch_convertible", 3), ("type_mismatch_unconvertible", 3)]:
    t = T(n); bad = 0; unconv = 0
    for p, s, r in files(t):
        sch = pq.read_schema(local(p))
        if str(sch.field("status").type) == "string":
            bad += 1
            vals = pq.read_table(local(p))["status"].to_pylist()
            unconv += sum(1 for v in vals if not v.lstrip("-").isdigit())
        check_size = os.path.getsize(local(p)) == s
        if not check_size: check(f"{n}: manifest size matches disk", False, p)
    check(f"{n}: {expect_bad} files store status as string (table says long)", bad == expect_bad, f"found {bad}")
    check(f"{n}: unconvertible values = {0 if 'unconv' not in n else 1}", unconv == (1 if n.endswith("unconvertible") else 0), f"found {unconv}")

# case collision / dup column / truncated / poisoned / rle
t = T("case_collision_columns"); names = [f.name for f in t.schema().fields]
check("case_collision_columns: Host and host both in schema", {"Host", "host"} <= set(names))
t = T("duplicate_column_file"); dup = [p for p, _, _ in files(t) if pq.read_schema(local(p)).names.count("status") == 2]
check("duplicate_column_file: exactly 1 file with 'status' twice", len(dup) == 1)
t = T("truncated_parquet"); broken = []
for p, s, r in files(t):
    if os.path.getsize(local(p)) != s: broken.append(p)
    try: pq.read_metadata(local(p))
    except Exception: pass
unreadable = 0
for p, s, r in files(t):
    try: pq.read_metadata(local(p))
    except Exception: unreadable += 1
check("truncated_parquet: 1 file with size mismatch and unreadable footer", len(broken) == 1 and unreadable == 1)
t = T("poisoned_file_in_hour"); bad = [p for p, _, _ in files(t) if str(pq.read_schema(local(p)).field("status").type) == "string"]
check("poisoned_file_in_hour: exactly 1 of 40 files bad, all in one hour", len(bad) == 1 and len(files(t)) == 40)
t = T("rle_page_version_v2")
check("rle_page_version_v2: property set", t.properties.get("write.parquet.page-version") == "v2")
md = pq.read_metadata(local(files(t)[0][0]))
check("rle_page_version_v2: file has a boolean column", "ok" in [md.schema.column(i).name for i in range(md.num_columns)])

# bloat
e = json.load(open(f"{root}/expected/bloat_large_manifests.json"))
check("bloat_large_manifests: 1 big manifest", e["manifest_count"] == 1 and e["manifest_bytes_largest"] > 5_000_000, f"{e['manifest_bytes_largest']:,}B for {e['live_references']} files")
e = json.load(open(f"{root}/expected/bloat_large_metadata_json.json"))
check("bloat_large_metadata_json: 500 snapshots", e["snapshots"] == 500, f"metadata.json={e['metadata_json_bytes']:,}B, log={e['metadata_log_entries']}")
print("\nALL PASS" if ok else "\nFAILURES ABOVE"); sys.exit(0 if ok else 1)
