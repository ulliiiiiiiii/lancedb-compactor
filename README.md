# lancedb-compactor

Keeps LanceDB tables small. It compacts data files and removes old versions only when the machine has the memory
for it. With `--keep-manifests` it can also prune old version files cheaply when even that is out of reach.

## Why

LanceDB keeps every version of a table. Each write adds a manifest that lists the table's data files, so a table
that is written often and never optimized grows through its manifests alone. A knowledge base written every few
seconds reached
**160 GB, 158 GB of it old versions** (59,000 manifest files), for 0.7 GB of actual data, and filled the disk.

`Table.optimize()` fixes that, but on that backlog it needed close to 3 GB of memory on a machine that was busy
with other work. Running out of memory halfway helps nobody. This tool:

1. **prunes old manifests first** if you ask for it (`--keep-manifests N`). Deleting files costs almost nothing and
   keeps the disk from filling up even when optimize cannot run;
2. **runs optimize only with enough free memory** (`--min-free-memory`, from `MemAvailable`), otherwise it says so
   and stops;
3. reports manifests, data files and size before and after, per table, as text or JSON.

Run it from a timer with a hard memory limit (see [contrib/](contrib)). A compaction that needs more than the limit
then only ends itself.

## Quick start

```sh
pip install git+https://github.com/ulliiiiiiiii/lancedb-compactor

lancedb-compactor ~/data/knowledge.lancedb --dry-run      # what would happen
lancedb-compactor ~/data/knowledge.lancedb                # optimize every table, versions older than 1 h go
lancedb-compactor ~/data/knowledge.lancedb --keep-manifests 500 --table documents
```

Output from a copy of a real table after 400 small writes (rows added and deleted again), all three runs with
`--older-than 0s`: first `--keep-manifests 50` with a memory floor that held optimize back, then optimize, then
optimize with `--delete-unverified`. Only one data fragment was live, so there was nothing to compact and the
version stays; optimize removed old versions and files. All 9,319 rows had the same checksum before and after.

```text
documents: manifests 401 -> 50, data files 201 -> 201, size 19.1 MiB -> 18.8 MiB, 351 old manifests pruned, optimize skipped: not enough free memory (or unknown)
documents: manifests 50 -> 1, data files 201 -> 176, size 18.8 MiB -> 18.5 MiB, optimize 0.0 s, version 64783 -> 64783
documents: manifests 1 -> 1, data files 176 -> 1, size 18.5 MiB -> 17.4 MiB, optimize 0.0 s, version 64783 -> 64783
```

## Options

| Option | Default | Meaning |
|---|---|---|
| `--table NAME` | all tables | table to maintain, repeatable |
| `--older-than AGE` | `1h` | versions older than this are removed by optimize (`90s`, `30m`, `1h`, `7d`) |
| `--min-free-memory SIZE` | `2G` | run optimize only with this much available memory (skipped if it cannot be read); `0` runs it always |
| `--keep-manifests N` | off | also delete manifest files directly, keeping the newest N |
| `--delete-unverified` | off | also delete unreferenced files younger than seven days (see below) |
| `--dry-run` | | only report |
| `--json` | | one JSON object per table, for monitoring |

Each table gets its own line, also when it fails. The exit code is 1 if a table could not be maintained, otherwise
0. A run that held optimize back because of memory also ends with 0.

## How careful the manifest pruning is

Pruning bypasses LanceDB's API, so it only acts when it can be sure what it deletes:

- the manifests use LanceDB's V2 naming scheme (20 digits, `2**64 - 1 - version`, so the smallest name is the
  newest version);
- the newest manifest is at least as new as `_versions/latest_version_hint.json`;
- the table has no tags (tags pin old versions);
- the newest N manifests always stay. Writers only ever build on the newest version, so they are not affected.
  Readers that check out an old version on purpose (time travel) lose the versions that were pruned.

Data files that only the pruned versions used stay on disk until optimize removes them. LanceDB deletes such
unreferenced files only once they are seven days old, because a file that is younger could belong to a write in
progress. If nothing else writes to the table during the run (for example, the writer is stopped),
`--delete-unverified` removes them right away.

## Running it hourly

```sh
cp contrib/lancedb-compactor.service contrib/lancedb-compactor.timer ~/.config/systemd/user/
# edit the database path in the service, then:
systemctl --user daemon-reload
systemctl --user enable --now lancedb-compactor.timer
```

The service runs with `Nice=10`, idle I/O priority, `MemoryMax=2G` and `MemorySwapMax=0`. If optimize needs more,
the kernel ends the compaction, and the rest of the machine keeps going.

## Requirements

Python 3.10 or newer and `lancedb` (installed with the package). Pruning and the size report only read and delete
files; optimize goes through LanceDB itself.

## Development

```sh
pip install -e ".[dev]"
pytest
ruff check .
```

The tests build small tables in a temporary folder and check that every row survives pruning and compaction.

## License

MIT
