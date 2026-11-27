"""Keep LanceDB tables small: compact small data files and drop old versions, but only when the machine has the
memory for it, and optionally prune old version manifests cheaply when even that is out of reach.

LanceDB keeps every version of a table. Each write adds a manifest that lists all data files, so a table that is
written often and never optimized grows by its manifests alone: one table here reached 160 GB, 158 GB of it old
versions, for 0.7 GB of actual data. `Table.optimize` compacts the data files and removes old versions, but on a big
backlog it needs gigabytes of memory, and running out of memory in the middle helps nobody.

What this tool does per table:

1. With --keep-manifests N it deletes old manifest files beyond the newest N right away. That costs almost nothing
   and keeps the disk from filling up while optimize cannot run. It only acts on LanceDB's V2 naming scheme, only if
   the newest file matches latest_version_hint.json, and never if the table has tags. Data files that only those old
   versions used are removed by optimize later: LanceDB deletes unreferenced files after seven days, or right away
   with --delete-unverified while nothing else writes to the table.
2. If enough memory is available (--min-free-memory, from MemAvailable), it runs optimize with the given age, which
   compacts data files, removes versions older than that, and updates indexes. Otherwise it says so and stops.

Run it from a timer with a hard memory limit (see contrib/), so that a compaction that needs more than allowed only
ends itself."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import timedelta
from pathlib import Path

__version__ = "0.1.0"
SUMMARY = "Compact LanceDB tables and remove old versions, only when there is enough free memory."

U64 = 2**64 - 1
V2_NAME = re.compile(r"^\d{20}\.manifest$")  # 2**64 - 1 - version, zero-padded: the smallest name is the newest
SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", re.IGNORECASE)
AGE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd])\s*$", re.IGNORECASE)


def parse_size(text: str) -> int:
    """Bytes from "2G", "512M", "1.5g" or a plain number."""
    match = SIZE.match(text or "")
    if not match:
        raise argparse.ArgumentTypeError(f"not a size: {text!r} (examples: 2G, 512M)")
    return int(float(match.group(1)) * 1024 ** " kmgt".index(match.group(2).lower() or " "))


def parse_age(text: str) -> timedelta:
    """A time span from "1h", "30m", "7d" or "90s"."""
    match = AGE.match(text or "")
    if not match:
        raise argparse.ArgumentTypeError(f"not an age: {text!r} (examples: 1h, 30m, 7d)")
    unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[match.group(2).lower()]
    return timedelta(**{unit: float(match.group(1))})


def available_memory() -> int | None:
    """MemAvailable in bytes on Linux; elsewhere the free physical memory the system reports, or None."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    try:
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return None


def folder_stats(table_dir: Path) -> dict:
    """Manifests, data files and bytes of a table folder."""
    files = [p for p in table_dir.rglob("*") if p.is_file()]
    return {"manifests": sum(1 for p in files if p.parent.name == "_versions" and p.suffix == ".manifest"),
            "data_files": sum(1 for p in files if p.parent.name == "data"),
            "bytes": sum(p.stat().st_size for p in files)}


def prune_manifests(table_dir: Path, keep: int, dry_run: bool = False) -> tuple[int, str]:
    """Delete manifest files beyond the newest `keep`. Returns (number deleted, or that would be deleted, and the
    reason when nothing was done). The newest manifest always stays."""
    if keep < 1:
        raise ValueError("keep at least one manifest")
    versions = table_dir / "_versions"
    names = sorted(p.name for p in versions.glob("*.manifest"))
    if len(names) <= keep:
        return 0, f"only {len(names)} manifests"
    if any(p.is_file() for p in (table_dir / "_refs").rglob("*")):
        return 0, "the table has tags, which pin old versions"
    if not all(V2_NAME.match(n) for n in names):
        return 0, "manifests do not use the V2 naming scheme"
    try:
        hint = json.loads((versions / "latest_version_hint.json").read_text())["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return 0, "latest_version_hint.json is missing or unreadable"
    if U64 - int(names[0][:20]) < int(hint):
        return 0, "the newest manifest is older than latest_version_hint.json"
    old = names[keep:]
    if not dry_run:
        for name in old:
            (versions / name).unlink(missing_ok=True)
    return len(old), ""


def table_names(db) -> list[str]:
    """All tables of a database; newer LanceDB pages the list, older versions only have table_names()."""
    if not hasattr(db, "list_tables"):
        return list(db.table_names())
    names, token = [], None
    while True:
        page = db.list_tables(page_token=token)
        names += list(page.tables)
        token = page.page_token
        if not token:
            return names


def compact(table, older_than: timedelta, delete_unverified: bool = False):
    """Run LanceDB's optimize: compact data files, remove versions older than `older_than`, update indexes. With
    `delete_unverified` also files no version references that are younger than seven days, which is only safe
    while nothing else writes to the table."""
    return table.optimize(cleanup_older_than=older_than, delete_unverified=delete_unverified)


def _gib(n: int) -> str:
    return f"{n / 2**30:.2f} GiB" if n >= 2**30 else f"{n / 2**20:.1f} MiB"


def run(db_path: Path, tables: list[str], older_than: timedelta, min_memory: int, keep_manifests: int | None,
        dry_run: bool, connect=None, delete_unverified: bool = False) -> list[dict]:
    """Prune and compact each table. Returns one report per table."""
    if connect is None:
        import lancedb

        connect = lancedb.connect
    db = connect(str(db_path))
    names = tables or table_names(db)
    reports = []
    for name in names:
        table_dir = db_path / f"{name}.lance"
        if not table_dir.is_dir():
            reports.append({"table": name, "error": "no such table folder"})
            continue
        report: dict = {"table": name, "before": folder_stats(table_dir)}
        try:
            _maintain(db, name, table_dir, report, older_than, min_memory, keep_manifests, dry_run, delete_unverified)
        except (OSError, RuntimeError, ValueError) as exc:  # one broken table must not hide the others
            report["error"] = f"{type(exc).__name__}: {exc}"
        report["after"] = folder_stats(table_dir)
        reports.append(report)
    return reports


def _maintain(db, name: str, table_dir: Path, report: dict, older_than: timedelta, min_memory: int,
              keep_manifests: int | None, dry_run: bool, delete_unverified: bool) -> None:
    if keep_manifests is not None:
        pruned, reason = prune_manifests(table_dir, keep_manifests, dry_run)
        report["pruned_manifests"] = pruned
        if reason:
            report["prune_skipped"] = reason
    memory = available_memory()
    report["memory_available"] = memory
    if min_memory and (memory is None or memory < min_memory):
        report["optimize"] = "skipped: not enough free memory (or unknown)"
    elif dry_run:
        report["optimize"] = "would run"
    else:
        table = db.open_table(name)
        started, version = time.monotonic(), table.version
        stats = compact(table, older_than, delete_unverified)
        report["optimize"] = {"seconds": round(time.monotonic() - started, 1), "version_before": version,
                              "version_after": table.version, "stats": str(stats)}


def describe(r: dict) -> str:
    if "before" not in r or "optimize" not in r:
        return f"{r['table']}: {r.get('error', 'not maintained')}"
    b, a = r["before"], r["after"]
    parts = [f"{r['table']}: manifests {b['manifests']} -> {a['manifests']}",
             f"data files {b['data_files']} -> {a['data_files']}", f"size {_gib(b['bytes'])} -> {_gib(a['bytes'])}"]
    if "prune_skipped" in r:
        parts.append(f"pruning skipped ({r['prune_skipped']})")
    elif "pruned_manifests" in r:
        parts.append(f"{r['pruned_manifests']} old manifests pruned")
    opt = r["optimize"]
    parts.append(f"optimize {opt['seconds']} s, version {opt['version_before']} -> {opt['version_after']}"
                 if isinstance(opt, dict) else f"optimize {opt}")
    return ", ".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lancedb-compactor", description=SUMMARY)
    parser.add_argument("database", type=Path, help="folder of the LanceDB database")
    parser.add_argument("--table", action="append", default=[], help="table to maintain (default: all); repeatable")
    parser.add_argument("--older-than", type=parse_age, default=parse_age("1h"), metavar="AGE",
                        help="remove versions older than this (default: 1h)")
    parser.add_argument("--min-free-memory", type=parse_size, default=parse_size("2G"), metavar="SIZE",
                        help="run optimize only with this much available memory, 0 for always (default: 2G)")
    parser.add_argument("--keep-manifests", type=int, metavar="N",
                        help="also delete old manifest files directly, keeping the newest N (off by default)")
    parser.add_argument("--delete-unverified", action="store_true",
                        help="also delete unreferenced files younger than seven days, such as those left by "
                             "--keep-manifests; only while nothing else writes to the table")
    parser.add_argument("--dry-run", action="store_true", help="only report, change nothing")
    parser.add_argument("--json", action="store_true", help="one JSON object per table")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if args.keep_manifests is not None and args.keep_manifests < 1:
        parser.error("--keep-manifests must be at least 1")
    if not args.database.is_dir():
        parser.error(f"{args.database} is not a folder")
    try:
        reports = run(args.database, args.table, args.older_than, args.min_free_memory, args.keep_manifests,
                      args.dry_run, delete_unverified=args.delete_unverified)
    except (OSError, RuntimeError, ValueError) as exc:  # the database itself cannot be opened
        print(f"lancedb-compactor: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for r in reports:
        print(json.dumps(r) if args.json else describe(r), flush=True)
    return 1 if any("error" in r for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
