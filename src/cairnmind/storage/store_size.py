"""How large the store is (#184): rows and approximate bytes per collection, and disk use of the data directory.

Read only, through a store from ``Store.open_readonly``: nothing is started, created or written. No query
returns text, a vector or a whole row, and nothing from a record or a source is printed; the store's own
names (source kinds, namespaces, the project's name) are made safe for a terminal first.

What it costs, so that a large store is not slow to measure:

- Row counts are ``count(*)`` queries. Sources, chunks and jobs are counted per group (kind, current or
  replaced, state) in one GROUP BY pass each, which the engine runs without returning any text.
- Bytes are the length of each row's JSON form, measured in the engine (``@this.toJSON().length()``), so
  the text is never sent here. For a collection of at most EXACT_ROWS rows the lengths are summed exactly.
  Above that, SAMPLE_POINTS windows of SAMPLE_WINDOW rows are read at random positions, one in each
  equal part of the collection (``SKIP``/``LIMIT`` in storage order, so the windows do not depend on how
  ids look), and the mean is multiplied by the exact count; such figures are marked ``sampled``. The engine
  measures only the rows of a window, not the rows it skips. Many small windows rather than a few large
  ones, because rows written together (one bucket, one ingestion) tend to be alike.
- One project's rows are always summed exactly: the engine reaches them through the project index, where a
  window at an offset costs about as much as reading every row up to it, so sampling would cost more.
- Chunks are grouped by the kind of their source, which needs one row per source: its id and kind
  (sources are paged by id) and its chunk count. These rows carry no text; their number grows with the
  number of sources.
- The figures are not one snapshot: each is its own query, so a row the service writes meanwhile can be
  counted in one figure and not in another. Chunks whose source is not found are shown as such.
- Disk use is a walk over the data directory that reads file sizes only.
"""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from cairnmind.config import BACKUP_SUFFIXES
from cairnmind.memory.brief import _line
from cairnmind.pal.private_files import is_link
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.storage.sql import IDENTIFIER
from cairnmind.storage.store_backup import TEMPORARY_PREFIX

EXACT_ROWS = 1000
SAMPLE_POINTS = 32
SAMPLE_WINDOW = 8
KIND_PAGE = 10000
SAFETY_SHOWN = 10  # safety backups listed by name in the text report
# A fixed seed: the same store gives the same figures each time it is measured.
SEED = 184
STATES = ("current", "replaced")
# Collections whose rows belong to no project: for one project they are shown as store-wide, not as 0.
STORE_WIDE = ("journal_state", "ingestion_inbox")
_LENGTH = "@this.toJSON().length()"
_MISSING = object()  # the kind of chunks whose source is not found


class _Collection:
    """One collection, optionally limited to a project: its count and the length of its rows."""

    def __init__(self, store, name, project_id=None, key="project_id"):
        self.store, self.name, self.project_id, self.key = store, name, project_id, key

    def _base_where(self):
        from cairnmind.storage.storage_query import eq
        return [eq(self.key, self.project_id)] if self.project_id else []

    def rows(self) -> int:
        from cairnmind.storage.storage_query import db_count
        return db_count(self.store, self.name, self._base_where())

    def exact_bytes(self) -> int:
        return self.store.backend.measure_collection_exact_bytes(
            self.name, project_id=self.project_id, project_key=self.key
        )

    def sample(self, rows: int, fields=""):
        """Up to SAMPLE_POINTS windows of SAMPLE_WINDOW rows, one at a random position in each equal part of
        the ``rows`` rows, each row with its length."""
        return self.store.backend.measure_collection_sample(
            self.name,
            rows,
            project_id=self.project_id,
            project_key=self.key,
            fields=fields,
            sample_points=SAMPLE_POINTS,
            sample_window=SAMPLE_WINDOW,
            seed=SEED,
        )

    def grouped(self, group_fields: tuple[str, ...], *, include_bytes: bool = True):
        return self.store.backend.measure_collection_grouped(
            self.name,
            group_fields,
            project_id=self.project_id,
            project_key=self.key,
            include_bytes=include_bytes,
        )


def _measure(collection, fields=""):
    """(rows, bytes, sampled, sample) of a collection; the sample is empty when the bytes are exact."""
    rows = collection.rows()
    if rows <= EXACT_ROWS or collection.project_id:
        return rows, collection.exact_bytes() if rows else 0, False, []
    sample = collection.sample(rows, fields)
    if not sample:
        return rows, None, True, []
    return rows, round(sum(int(row.get("b") or 0) for row in sample) / len(sample) * rows), True, sample


def _estimate(groups, sample, key, total_rows, total_bytes):
    """Bytes per group from the sampled rows of that group, else from the mean of the whole collection."""
    mean = (total_bytes / total_rows) if total_rows and total_bytes is not None else None
    sums, counts = {}, {}
    for row in sample:
        group = key(row)
        sums[group] = sums.get(group, 0) + int(row.get("b") or 0)
        counts[group] = counts.get(group, 0) + 1
    for group, value in groups.items():
        local = sums[group] / counts[group] if counts.get(group) else mean
        value["bytes"] = None if local is None else round(local * value["rows"])


def _state(value) -> str:
    return "current" if value is True else "replaced"


def _kinds(groups, found=False):
    """{(kind, state): {rows, bytes}} as a list of kinds, each with its current and replaced rows.

    With ``found`` each entry says whether its source was found; chunks of a missing source have kind None."""
    listed = []
    for kind in sorted({kind for kind, _ in groups}, key=lambda kind: (kind is _MISSING, str(kind))):
        entry = {"kind": None if kind is _MISSING else kind}
        if found:
            entry["source_found"] = kind is not _MISSING
        listed.append({**entry, **{state: groups.get((kind, state), {"rows": 0, "bytes": 0}) for state in STATES}})
    return listed


def _sources(store, project_id):
    collection = _Collection(store, "sources", project_id)
    rows, size, sampled, sample = _measure(collection, "kind, is_current, ")
    groups = {}
    for row in collection.grouped(("kind", "is_current"), include_bytes=not sampled):
        groups[(row.get("kind"), _state(row.get("is_current")))] = {
            "rows": int(row.get("n") or 0), "bytes": int(row.get("b") or 0)}
    if sampled:
        _estimate(groups, sample, lambda row: (row.get("kind"), _state(row.get("is_current"))), rows, size)
    return (rows, size, sampled), {"sampled": sampled, "kinds": _kinds(groups)}


def _source_kinds(store, project_id):
    """The kind of every source of the store or project, read in pages by id; no text is read."""
    from cairnmind.storage.storage_query import asc, db_find, eq, gt
    kinds, after = {}, ""
    while True:
        conds = [gt("id", after)]
        if project_id:
            conds.append(eq("project_id", project_id))
        page = db_find(store, "sources", conds, columns=("id", "kind"), order_by=(asc("id"),), limit=KIND_PAGE)
        kinds.update((row.get("id"), row.get("kind")) for row in page)
        if len(page) < KIND_PAGE:
            return kinds
        after = page[-1].get("id")


def _chunks(store, project_id):
    collection = _Collection(store, "chunks", project_id)
    rows, size, sampled, sample = _measure(collection, "source_id, is_current, ")
    # The chunk groups first, then the kinds: a source written in between is then only among the kinds.
    per_source = collection.grouped(("source_id", "is_current"), include_bytes=not sampled)
    kinds = _source_kinds(store, project_id)

    def key(row):
        return kinds.get(row.get("source_id"), _MISSING), _state(row.get("is_current"))

    groups = {}
    for row in per_source:
        group = groups.setdefault(key(row), {"rows": 0, "bytes": 0})
        group["rows"] += int(row.get("n") or 0)
        group["bytes"] += int(row.get("b") or 0)
    if sampled:
        _estimate(groups, sample, key, rows, size)
    return (rows, size, sampled), {"sampled": sampled, "kinds": _kinds(groups, found=True)}


def _vector_types(store, project_id):
    """Every vector_* type in the schema, with its registry entry (namespace, dimension, project) if any.

    For one project only the types registered to it; a type without a registry entry is shown for the store."""
    from cairnmind.storage.storage_query import db_find, db_list_collections
    from cairnmind.store import EXPORT_TYPES
    registry = {
        row.get("type_name"): row
        for row in db_find(store, "vector_indexes", columns=("type_name", "namespace", "dimension", "project_id"))
    }
    # A name that is not a plain identifier is not one the product made, and is not queried.
    collections = db_list_collections(store)
    names = sorted(name for name in collections
                   if name.startswith("vector_") and name not in EXPORT_TYPES
                   and IDENTIFIER.fullmatch(name))
    found = []
    for name in names:
        entry = registry.get(name) or {}
        if project_id and entry.get("project_id") != project_id:
            continue
        found.append({"name": name, "namespace": entry.get("namespace"), "dimension": entry.get("dimension"),
                      "project_id": entry.get("project_id")})
    return found


def _collections(store, project_id):
    from cairnmind.store import EXPORT_TYPES
    measured = {}
    for name in EXPORT_TYPES:
        if name in ("sources", "chunks"):
            continue
        if project_id and name in STORE_WIDE:
            measured[name] = (None, None, False)
            continue
        key = "id" if name == "projects" else "project_id"
        measured[name] = _measure(_Collection(store, name, project_id, key))[:3]
    return measured


def _tree(path: Path) -> dict:
    """The size of the files under a path (or of the file), without following links; sizes only."""
    absent = {"path": str(path), "exists": False, "files": 0, "bytes": 0}
    try:
        info = os.lstat(path)
    except OSError:
        return absent
    if is_link(path) or stat.S_ISLNK(info.st_mode):
        return absent
    if stat.S_ISREG(info.st_mode):
        return {"path": str(path), "exists": True, "files": 1, "bytes": info.st_size}
    if not stat.S_ISDIR(info.st_mode):
        return absent
    total = files = 0
    for root, _directories, names in os.walk(path, followlinks=False):
        for name in names:
            try:
                entry = os.lstat(os.path.join(root, name))
            except OSError:
                continue  # removed while walking
            files += 1
            total += entry.st_size
    return {"path": str(path), "exists": True, "files": files, "bytes": total}


def _backups(directory: Path) -> dict:
    groups = {name: {"count": 0, "bytes": 0} for name in ("scheduled", "before_schema", "before_restore", "other")}
    if directory.is_dir() and not is_link(directory):
        try:
            entries = list(directory.iterdir())
        except OSError:
            entries = []
        for path in entries:
            if path.name.startswith(".") and not path.name.startswith(TEMPORARY_PREFIX):
                continue
            try:
                info = os.lstat(path)
            except OSError:
                continue  # completed, pruned, or removed while listing
            # A backup still being written, or left by a killed one, takes space too: it counts as other.
            if is_link(path) or stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                continue
            stem = next((path.name[:-len(suffix)] for suffix in BACKUP_SUFFIXES if path.name.endswith(suffix)), None)
            group = ("scheduled" if stem is not None and stem.isdigit() else
                     "before_schema" if path.name.startswith("before-schema-") else
                     "before_restore" if path.name.startswith("before-restore-") else "other")
            groups[group]["count"] += 1
            groups[group]["bytes"] += info.st_size
    # Each safety backup by name (#190): nothing deletes them but `cairnmind store prune-backups`.
    from cairnmind.storage.store_prune import safety_backups
    safety = [{key: entry[key] for key in ("name", "kind", "bytes", "modified")} for entry in safety_backups(directory)]
    return {"path": str(directory), **groups, "safety": safety}


def _old_engine_logs(log: Path) -> dict:
    """The engine.log.<n> copies that engine.rotate_log keeps beside engine.log (#190); links are not counted."""
    files = total = 0
    if log.parent.is_dir() and not is_link(log.parent):
        try:
            entries = list(log.parent.iterdir())
        except OSError:
            entries = []
        for path in entries:
            suffix = path.name[len(log.name) + 1:]
            if not path.name.startswith(log.name + ".") or not suffix.isdigit():
                continue
            try:
                info = os.lstat(path)
            except OSError:
                continue  # removed while listing
            if stat.S_ISREG(info.st_mode):
                files += 1
                total += info.st_size
    return {"path": str(log.parent), "exists": files > 0, "files": files, "bytes": total}


def _disk(settings) -> dict:
    data = Path(settings.data_dir)
    agents = data / "runtime" / "agents"
    journals = _tree(agents)
    sessions = 0
    if journals["exists"] and agents.is_dir() and not is_link(agents):
        try:
            agent_entries = list(agents.iterdir())
        except OSError:
            agent_entries = []
        for path in agent_entries:
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if not is_link(path) and not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode):
                sessions += 1
    journals = {"path": journals["path"], "exists": journals["exists"], "sessions": sessions,
                "files": journals["files"], "bytes": journals["bytes"]}
    from cairnmind.storage.database_mode import storage_summary
    return {"storage": storage_summary(settings),
            "data_dir": _tree(data), "databases": _tree(data / "arcade" / "databases"),
            "database": _tree(data / "arcade" / "databases" / settings.arcade_database),
            "engine_log": _tree(data / "arcade" / "engine.log"),
            "old_engine_logs": _old_engine_logs(data / "arcade" / "engine.log"),
            "engine_logs": _tree(data / "arcade" / "log"),
            "backups": _backups(data / "backups"), "agent_journals": journals}


def measure(store, project_id: str | None = None) -> dict:
    """The size report of the store, or of one project's rows; the disk part is always the whole directory."""
    from cairnmind.storage.storage_query import db_find_one, db_group_counts
    started = time.monotonic()
    project = None
    if project_id:
        found_project = db_find_one(store, "projects", {"id": project_id}, columns=("id", "name"))
        if not found_project:
            raise ValueError(f"Unknown project: {project_id}")
        project = {"id": found_project["id"], "name": found_project.get("name")}
    measured = _collections(store, project_id)
    measured["sources"], sources = _sources(store, project_id)
    measured["chunks"], chunks = _chunks(store, project_id)
    vectors = _vector_types(store, project_id)
    for vector in vectors:
        vector["rows"], vector["bytes"], vector["sampled"] = _measure(_Collection(store, vector["name"], project_id))[:3]
        measured[vector["name"]] = (vector["rows"], vector["bytes"], vector["sampled"])
    namespaces = {}
    for vector in vectors:
        entry = namespaces.setdefault(vector["namespace"], {"namespace": vector["namespace"], "types": 0, "rows": 0,
                                                            "bytes": 0, "sampled": False})
        entry["types"] += 1
        entry["rows"] += vector["rows"]
        entry["bytes"] = None if entry["bytes"] is None or vector["bytes"] is None else entry["bytes"] + vector["bytes"]
        entry["sampled"] = entry["sampled"] or vector["sampled"]
    jobs = {
        str(row.get("state")): int(row.get("n") or 0)
        for row in db_group_counts(
            store, "jobs", ("state",), {"project_id": project_id} if project_id else (), count_alias="n"
        )
    }
    from cairnmind.store import EXPORT_TYPES
    order = [*EXPORT_TYPES, *(vector["name"] for vector in vectors)]
    report = {
        "project": project,
        "method": {"exact_rows": EXACT_ROWS, "sample_rows": SAMPLE_POINTS * SAMPLE_WINDOW,
                   "bytes": "length of each row's JSON form in the engine; equal to UTF-8 bytes for ASCII text"},
        "collections": [{"name": name, "rows": measured[name][0], "bytes": measured[name][1],
                         "sampled": measured[name][2], "store_wide": bool(project_id) and name in STORE_WIDE}
                        for name in order],
        "sources": sources, "chunks": chunks,
        "vectors": {"types": vectors,
                    "namespaces": sorted(namespaces.values(), key=lambda row: str(row["namespace"]))},
        "jobs": jobs, "disk": _disk(store.settings),
    }
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["text"] = render(report)
    return report


def _size(value, sampled=False) -> str:
    if value is None:
        return "unknown"
    number, unit = float(value), "B"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if number < 1024 or unit == "TiB":
            break
        number /= 1024
    shown = f"{int(number)} B" if unit == "B" else f"{number:.1f} {unit}"
    return ("~" if sampled else "") + shown


def _name(value, limit=40) -> str:
    return "(none)" if value is None else _line(value, limit) or "(blank)"


def _namespace(row) -> str:
    """A namespace for a person; types without a registry entry have none, and a restore leaves old ones empty (#238)."""
    if row["namespace"] is not None:
        return _name(row["namespace"], 60)
    return "unregistered, empty (left by a restore)" if row["rows"] == 0 else "unregistered"


def _kind(row) -> str:
    return "(source not found)" if row.get("source_found") is False else _name(row["kind"])


def _safety_lines(safety) -> list[str]:
    """The safety backups, newest first, at most SAFETY_SHOWN of them; the JSON report lists them all."""
    if not safety:
        return []
    lines = ["  safety backups (newest first; delete old ones with `cairnmind store prune-backups --keep K`)"]
    lines += [f"    {entry['modified']}  {_size(entry['bytes']):>10}  {_name(entry['name'], 90)}"
              for entry in safety[:SAFETY_SHOWN]]
    if len(safety) > SAFETY_SHOWN:
        lines.append(f"    and {len(safety) - SAFETY_SHOWN} older (see --json)")
    return lines


def render(report) -> str:
    """The report for a person: counts and sizes only, with every name from the store made safe."""
    project = report["project"]
    lines = ["Store size" + (f" of project {_name(project['name'], 60)}" if project else " (all projects)"),
             f"Bytes are approximate ({report['method']['bytes']}); ~ marks a figure estimated from "
             f"{report['method']['sample_rows']} sampled rows.", "", "Collections"]
    width = max(len(row["name"]) for row in report["collections"])
    lines += [f"  {row['name']:<{width}}  store-wide, not per project" if row["store_wide"] else
              f"  {row['name']:<{width}}  {row['rows']:>10}  {_size(row['bytes'], row['sampled']):>12}"
              for row in report["collections"]]
    for title, part in (("Sources by kind", report["sources"]), ("Chunks by source kind", report["chunks"])):
        lines += ["", f"{title}: current / replaced"]
        lines += [f"  {_kind(row):<20}  {row['current']['rows']:>8} "
                  f"{_size(row['current']['bytes'], part['sampled']):>11}  /  {row['replaced']['rows']:>8} "
                  f"{_size(row['replaced']['bytes'], part['sampled']):>11}" for row in part["kinds"]] or ["  none"]
    lines += ["", "Vectors by namespace"]
    lines += [f"  {_namespace(row)}: {row['types']} type(s), {row['rows']} rows, "
              f"{_size(row['bytes'], row['sampled'])}" for row in report["vectors"]["namespaces"]] or ["  none"]
    lines += ["", "Jobs by state"]
    lines += [f"  {_name(state)}: {count}" for state, count in sorted(report["jobs"].items())] or ["  none"]
    disk = report["disk"]
    lines += ["", "Disk" + (" (the whole data directory, not only this project)" if project else ""),
              f"  data directory   {_size(disk['data_dir']['bytes']):>12}  {safe_text(disk['data_dir']['path'])}"]
    for label, key in (("databases", "databases"), ("this database", "database"), ("engine.log", "engine_log"),
                       ("old engine.log", "old_engine_logs"), ("engine logs", "engine_logs")):
        part = disk[key]
        lines.append(f"  {label:<15}  {_size(part['bytes']) if part['exists'] else 'absent':>12}")
    if (disk.get("storage") or {}).get("mode") == "connect":
        # Connect-only (#68): the database files and the server log are on the server, not in this directory.
        lines.append(f"  The database files and the server log are on the server at "
                     f"{safe_text(disk['storage']['url'])}; this machine cannot measure them.")
    backups = disk["backups"]
    for label, key in (("scheduled", "scheduled"), ("before-schema", "before_schema"),
                       ("before-restore", "before_restore"), ("other", "other")):
        lines.append(f"  backups {label:<15} {backups[key]['count']:>4} file(s) {_size(backups[key]['bytes']):>12}")
    lines += _safety_lines(backups["safety"])
    journals = disk["agent_journals"]
    lines.append(f"  agent journals   {journals['sessions']:>4} session(s) {_size(journals['bytes']):>12}")
    lines.append(f"Measured in {report['elapsed_seconds']:.3f} s.")
    return "\n".join(lines)
