import argparse
import json
from datetime import timedelta

import lancedb
import pytest

import lancedb_compactor as lc


def make_table(path, writes=30):
    """A table written in many small steps: one manifest and one data file per write."""
    db = lancedb.connect(str(path))
    table = db.create_table("docs", data=[{"id": 0, "text": "row 0", "vector": [0.0, 1.0]}])
    for i in range(1, writes):
        table.add([{"id": i, "text": f"row {i}", "vector": [float(i), 1.0]}])
    return db


def rows(path):
    table = lancedb.connect(str(path)).open_table("docs")
    return sorted((r["id"], r["text"]) for r in table.to_arrow().to_pylist())


def test_sizes_and_ages():
    assert lc.parse_size("2G") == 2 * 2**30 and lc.parse_size("512MiB") == 512 * 2**20 and lc.parse_size("0") == 0
    assert lc.parse_age("1h") == timedelta(hours=1) and lc.parse_age("30m") == timedelta(minutes=30)
    for bad in ("two gigs", "-1G"):
        with pytest.raises(argparse.ArgumentTypeError):
            lc.parse_size(bad)
    with pytest.raises(argparse.ArgumentTypeError):
        lc.parse_age("1 week")


def test_dry_run_changes_nothing(tmp_path):
    make_table(tmp_path)
    before = lc.folder_stats(tmp_path / "docs.lance")
    [report] = lc.run(tmp_path, [], timedelta(0), 0, 5, dry_run=True)
    assert report["pruned_manifests"] == 25 and report["optimize"] == "would run"
    assert lc.folder_stats(tmp_path / "docs.lance") == before == report["after"]


def test_pruning_keeps_the_newest_manifests_and_the_data(tmp_path):
    make_table(tmp_path)
    expected = rows(tmp_path)
    assert lc.prune_manifests(tmp_path / "docs.lance", 5) == (25, "")
    assert lc.folder_stats(tmp_path / "docs.lance")["manifests"] == 5
    assert rows(tmp_path) == expected
    lancedb.connect(str(tmp_path)).open_table("docs").add([{"id": 99, "text": "later", "vector": [9.0, 9.0]}])
    assert len(rows(tmp_path)) == 31  # still writable


def test_pruning_refuses_what_it_cannot_judge(tmp_path):
    make_table(tmp_path, writes=8)
    table_dir = tmp_path / "docs.lance"
    assert lc.prune_manifests(table_dir, 20) == (0, "only 8 manifests")
    (table_dir / "_refs" / "tags").mkdir(parents=True)
    (table_dir / "_refs" / "tags" / "v1.json").write_text("{}")
    assert lc.prune_manifests(table_dir, 2)[1] == "the table has tags, which pin old versions"
    (table_dir / "_refs" / "tags" / "v1.json").unlink()
    hint = table_dir / "_versions" / "latest_version_hint.json"
    hint.write_text(json.dumps({"version": 10**6}))
    assert lc.prune_manifests(table_dir, 2)[1] == "the newest manifest is older than latest_version_hint.json"
    hint.unlink()
    assert lc.prune_manifests(table_dir, 2)[1] == "latest_version_hint.json is missing or unreadable"
    (table_dir / "_versions" / "1.manifest").write_text("")
    assert lc.prune_manifests(table_dir, 2)[1] == "manifests do not use the V2 naming scheme"


def test_optimize_compacts_and_keeps_every_row(tmp_path):
    make_table(tmp_path)
    expected = rows(tmp_path)
    [report] = lc.run(tmp_path, ["docs"], timedelta(0), 0, None, dry_run=False)
    assert report["before"]["data_files"] == 30 and report["after"]["data_files"] < 30
    assert report["after"]["manifests"] < report["before"]["manifests"]
    assert report["optimize"]["version_after"] > report["optimize"]["version_before"]
    assert rows(tmp_path) == expected


def test_not_enough_memory_skips_optimize(tmp_path, monkeypatch):
    make_table(tmp_path, writes=5)
    monkeypatch.setattr(lc, "available_memory", lambda: 100 * 2**20)
    [report] = lc.run(tmp_path, [], timedelta(0), 2 * 2**30, None, dry_run=False)
    assert report["optimize"] == "skipped: not enough free memory (or unknown)"
    assert report["after"] == report["before"]


def test_command_line(tmp_path, capsys):
    make_table(tmp_path, writes=5)
    assert lc.main([str(tmp_path), "--dry-run", "--json", "--keep-manifests", "2"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["table"] == "docs" and report["pruned_manifests"] == 3
    assert lc.main([str(tmp_path), "--min-free-memory", "0", "--older-than", "0s"]) == 0
    assert "docs: manifests 5 ->" in capsys.readouterr().out
    assert lc.main([str(tmp_path), "--table", "missing", "--min-free-memory", "0"]) == 1


def test_files_left_by_pruning_go_with_delete_unverified(tmp_path):
    table = make_table(tmp_path, writes=3).open_table("docs")
    expected = rows(tmp_path)
    for i in range(20):  # churn: rows that come and go leave data files only old versions use
        table.add([{"id": 1000 + i, "text": "temporary", "vector": [0.0, 0.0]}])
        table.delete("text = 'temporary'")
    lc.prune_manifests(tmp_path / "docs.lance", 1)
    [kept] = lc.run(tmp_path, ["docs"], timedelta(0), 0, None, dry_run=False)
    [cleaned] = lc.run(tmp_path, ["docs"], timedelta(0), 0, None, dry_run=False, delete_unverified=True)
    assert kept["after"]["data_files"] > 3  # younger than seven days: kept without the option
    assert cleaned["after"]["data_files"] <= 3
    assert rows(tmp_path) == expected


def test_keep_must_leave_at_least_one_manifest(tmp_path):
    make_table(tmp_path, writes=3)
    with pytest.raises(ValueError):
        lc.prune_manifests(tmp_path / "docs.lance", 0)
    assert lc.folder_stats(tmp_path / "docs.lance")["manifests"] == 3


def test_a_broken_table_does_not_hide_the_others(tmp_path, capsys):
    make_table(tmp_path, writes=3)
    (tmp_path / "broken.lance").mkdir()
    assert lc.main([str(tmp_path), "--table", "broken", "--table", "docs", "--min-free-memory", "0"]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("broken: ") and out[1].startswith("docs: manifests 3 ->")
