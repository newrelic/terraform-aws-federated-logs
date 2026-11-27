from __future__ import annotations

from table_health.walk import walk


def test_walk_counts_every_live_reference(static_table, expected):
    for name in ("dup_separate_manifests", "dup_merged_manifest", "healthy"):
        facts = expected(name)
        w = walk(static_table(name))
        assert len(w.refs) == facts["live_references"]
        assert len(w.paths) == facts["distinct_files"]
        assert w.live_rows == facts["live_rows_from_manifests"]


def test_walk_groups_duplicates_and_keeps_their_data_files(static_table, expected):
    facts = expected("dup_separate_manifests")
    w = walk(static_table("dup_separate_manifests"))
    counts = {p.rsplit("/", 1)[-1]: len(refs) for p, refs in w.duplicates.items()}
    assert counts == facts["duplicated_files"]
    assert set(w.data_files) == set(w.duplicates)


def test_walk_keeps_data_files_for_requested_paths(static_table):
    table = static_table("healthy")
    some = sorted(walk(table).paths)[:2]
    w = walk(table, keep=set(some))
    assert set(w.data_files) == set(some)
    assert all(w.data_files[p].file_path == p for p in some)
