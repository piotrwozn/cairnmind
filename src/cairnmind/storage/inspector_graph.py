"""A page of the inspector's graph, and its counts, asked of the database (#450).

The graph the inspector shows is a view: every native vertex and edge, plus a node for each source, record, plan and
revision, which stands in for the native vertex of the same identifier (`record:ID`, `source:ID`, `plan:ID`). A request
used to read every row of the project, build that whole view and cut one page out of it. Here the database sums the
counts and the groups, and returns only the rows of the page: the first identifiers in order, then their rows and the
edges between them. The answers are the same as the whole read gave (tests/test_inspector_graph.py compares them).
They rest on what the writers guarantee: a vertex names a source of its project, an edge joins two vertices of its
project, and a native vertex with a prefixed identifier has the source, record or plan of that identifier (a memory
package that names one without its row is refused, and no other path writes one or deletes the row).

A request for one worktree of a project that has other roots leaves out what that worktree holds back: the rows whose
root, worktree or file path name another root, the vertices and edges of their sources, and the edges to such a vertex.
`held` finds them once per watermark, from the distinct values the rows carry, as the whole read matches each row.
"""
from __future__ import annotations

from collections import Counter

from cairnmind.storage.storage_query import (
    all_of,
    any_of,
    asc,
    col,
    db_count,
    db_find,
    db_group_counts,
    eq,
    gt,
    gte,
    is_in,
    is_not_null,
    is_null,
    lt,
    not_in,
)

TRANSCRIPT =("transcript", "transcript_unknown", "converted_transcript")
FILE_KINDS = ("code", "document", "file")
FIELDS = {
    "sources": "id,kind,uri,is_current,created_at,metadata.root AS root,metadata.worktree AS worktree,metadata.worktree_root AS worktree_root,metadata.path AS path,metadata.relative_path AS relative_path,metadata.evidence_ref AS evidence_ref,metadata.portable_ref AS portable_ref,metadata.role AS role,metadata.client AS client,metadata.session_id AS session_id,metadata.origin_client AS origin_client,metadata.origin_evidence AS origin_evidence,metadata.source_timestamp AS source_timestamp,metadata.byte_offset AS byte_offset",
    "records": "id,kind,status,version,metadata.root AS root,metadata.worktree AS worktree,metadata.worktree_root AS worktree_root,metadata.path AS path",
    "plans": "id,title,version",
    "record_revisions": "id,record_id,version,snapshot.metadata.root AS root,snapshot.metadata.worktree AS worktree,snapshot.metadata.worktree_root AS worktree_root",
    "plan_revisions": "id,plan_id,version",
    "nodes": "id,kind,label,source_id,is_current,metadata.root AS root,metadata.worktree AS worktree,metadata.worktree_root AS worktree_root,metadata.path AS path",
    "edges": "id,from_id,to_id,kind,source_id,is_current,status",
}
KEEP_FIELDS = {  # what Held.keeps reads of a row
    "sources": "id,kind,uri,metadata.root AS root,metadata.worktree AS worktree,metadata.worktree_root AS worktree_root,metadata.path AS path",
    "records": "id,metadata.root AS root,metadata.worktree AS worktree,metadata.worktree_root AS worktree_root",
    "nodes": "id,source_id,metadata.root AS root,metadata.worktree AS worktree,metadata.worktree_root AS worktree_root",
    "record_revisions": "id,record_id,snapshot.metadata.root AS root,snapshot.metadata.worktree AS worktree,snapshot.metadata.worktree_root AS worktree_root",
    "plans": "id", "plan_revisions": "id"}
PREFIXES = {"sources": "source:", "records": "record:", "plans": "plan:",
            "record_revisions": "revision:record:", "plan_revisions": "revision:plan:"}

def _columns(fields):
    """The columns of a list of fields written `a,b.c AS d`, for the backend-neutral query."""
    return [col(*part.split(" AS ")) if " AS " in part else part for part in fields.split(",")]


COLUMNS = {table: _columns(fields) for table, fields in FIELDS.items()}
KEEP_COLUMNS = {table: _columns(fields) for table, fields in KEEP_FIELDS.items()}
# The native vertices no node replaces: an identifier that does not start with `source:`, `record:` or `plan:` (one that
# does lies in [prefix, prefix with its last character raised by one), so a range says it on both backends).
STANDING_IN = [any_of(lt("id", prefix), gte("id", prefix[:-1] + chr(ord(prefix[-1]) + 1))) for prefix in ("source:", "record:", "plan:")]


def build(pid, rows):
    """The nodes, edges and groups of the rows given, in the order the whole view has them."""
    nodes, edges, buckets = {}, {}, {}

    def node(identifier, kind, label, bucket, **extra):
        nodes[identifier] = {"id": identifier, "project_id": pid, "kind": kind, "label": str(label)[:200], **extra}
        buckets[identifier] = bucket

    def edge(identifier, first, second, kind, **extra):
        edges[identifier] = {"id": identifier, "project_id": pid, "from_id": first, "to_id": second,
                             "kind": kind, **extra}

    for row in rows["nodes"]:
        node(row["id"], row["kind"], row.get("label", row["id"]), "native:" + row["kind"],
             source_id=row.get("source_id"), historical=not row.get("is_current", True), entity_type="node")
    for row in rows["sources"]:
        message = row["kind"] in TRANSCRIPT
        role = row.get("role", "unknown")
        bucket = ("session:" + str(row.get("client") or "unknown") + ":" + str(row.get("session_id") or "unknown")) if message else "sources:" + row["kind"]
        node("source:" + row["id"], "message" if message and role in {"user", "assistant", "tool"} else "technical" if message else "source",
             f"{role}: {row['uri']}" if message else row["uri"], bucket, source_id=row["id"],
             role=role, client=row.get("client"), session_id=row.get("session_id"), historical=not row.get("is_current", True), entity_type="source")
        nodes["source:" + row["id"]].update(timestamp=row.get("source_timestamp") or row.get("created_at"),
                                              byte_offset=row.get("byte_offset"))
    for row in rows["records"]:
        node("record:" + row["id"], row["kind"], f"{row['kind']} · v{row['version']}", "records:" + row["kind"],
             record_id=row["id"], version=row["version"], status=row["status"], historical=row["status"] == "superseded", entity_type="record")
    for row in rows["plans"]:
        node("plan:" + row["id"], "plan", row["title"], "plans", plan_id=row["id"], version=row["version"], entity_type="plan")
    for table, owner, prefix in (("record_revisions", "record_id", "record"), ("plan_revisions", "plan_id", "plan")):
        for row in rows[table]:
            identifier = f"revision:{prefix}:{row['id']}"
            node(identifier, "revision", f"{prefix} v{row['version']}", "history:" + prefix,
                 entity_type="revision", owner_type=prefix, owner_id=row[owner], revision_id=row["id"], version=row["version"], historical=True)
            edge("history:" + identifier, identifier, prefix + ":" + row[owner], "version_of", structural=True)
    for row in rows["edges"]:
        edge(row["id"], row["from_id"], row["to_id"], row["kind"], source_id=row.get("source_id"),
             status=row.get("status"), historical=not row.get("is_current", True))
    return nodes, {identifier: item for identifier, item in edges.items() if item["from_id"] in nodes and item["to_id"] in nodes}, buckets


def group_rows(pid, buckets):
    return [{"id": "group:" + key, "group": key, "kind": "group", "label": key,
             "project_id": pid, "count": count, "expandable": True} for key, count in sorted(buckets.items())]


SCOPED = {"sources": "metadata", "records": "metadata", "nodes": "metadata", "record_revisions": "snapshot.metadata"}
HELD_LIMIT = 50000  # rows a scope may hold back before its page is cut out of the whole read instead
CACHED = 8  # scopes (a project's worktree at a watermark) an inspector remembers


class Held:
    """What a request's worktree holds back, as the whole read decides it, row by row.

    `bad` maps (table, field) to the distinct values of root, worktree or path that name another worktree (a path only
    for the file sources); `sources` and `records` are the identifiers of the rows that carry one, `own` those of the
    native vertices that carry one of their own, and `kept` those of the native vertices of a held source that stand
    for a record or plan in scope. A vertex whose source is held back is held back with it. Nothing held: `empty`, and
    every condition below is empty too.
    """

    def __init__(self):
        self.bad, self.sources, self.records, self.own, self.kept, self.dropped = {}, [], [], [], [], None

    @property
    def empty(self):
        return not self.bad

    def keeps(self, table, row):
        """Whether the scope keeps this row of `table` (read with the fields of FIELDS): the whole read's own match."""
        if self.empty:
            return True
        if self._sets is None:
            self._sets = {key: set(values) for key, values in self.bad.items()}, set(self.sources), set(self.records)
        bad, sources, records = self._sets
        if any(row.get(name) in bad.get((table, name), ()) for name in ("root", "worktree", "worktree_root")):
            return False
        if table == "sources" and row["kind"] in FILE_KINDS:
            if row.get("path") in bad.get(("sources", "path"), ()):
                return False
            if row.get("path") is None and row.get("uri") in bad.get(("sources", "uri"), ()):
                return False
        return not (row.get("source_id") in sources if table in ("nodes", "edges") else
                    row["record_id"] in records if table == "record_revisions" else False)

    _sets = None


def _checks(held, table):
    """The conditions that a row of `table` names another worktree by its own fields, and that it does not: (out, keep).

    A field a row does not have names nothing (`NULL` is not in a list, and not out of it either), so each `keep` says so.
    """
    out, keep = [], []
    for name in ("root", "worktree", "worktree_root"):
        if (table, name) in held.bad:
            field = f"{SCOPED[table]}.{name}"
            out.append(is_in(field, held.bad[(table, name)]))
            keep.append(any_of(is_null(field), not_in(field, held.bad[(table, name)])))
    if (table, "path") in held.bad:
        bad = held.bad[(table, "path")]
        out.append(all_of(is_in("kind", FILE_KINDS), is_in("metadata.path", bad)))
        keep.append(any_of(not_in("kind", FILE_KINDS), is_null("metadata.path"), not_in("metadata.path", bad)))
    if (table, "uri") in held.bad:
        bad_u = held.bad[(table, "uri")]
        out.append(all_of(is_in("kind", FILE_KINDS), is_null("metadata.path"), is_in("uri", bad_u)))
        keep.append(any_of(not_in("kind", FILE_KINDS), is_not_null("metadata.path"), is_null("uri"), not_in("uri", bad_u)))
    return out, keep


def inside(held, table):
    """The conditions that keep the rows of `table` the scope keeps; none when it holds back none of them."""
    parts = _checks(held, table)[1] if table in SCOPED else []
    for belongs, ids, field in ((table in ("nodes", "edges"), held.sources, "source_id"),
                                (table == "record_revisions", held.records, "record_id")):
        if belongs and ids:
            parts.append(any_of(is_null(field), not_in(field, ids)))
    return parts


def held(inspector, scope, watermark=None):
    """What the scope holds back, or None when the database cannot cut the page (the whole read answers then).

    Every distinct root and worktree the project's rows name, and every path of its file sources, goes through the
    match the whole read applies to each row (one row each, not one per vertex); the rows that carry a value that does
    not match are what is held back. None for a value that is not text, or when more than HELD_LIMIT rows are held.

    Finding them takes a scan of each table. With the journal's watermark of the request's snapshot they are remembered
    (at most CACHED scopes): the same scope at the same watermark is the same answer, and any write moves the watermark.
    Limit: the match resolves stored paths on disk, so a link inside a stored value that is re-pointed with no write
    keeps the old verdict until the next write; the roots of the request are re-resolved every time (they are in the key).
    """
    store, root = inspector.store, scope[1]
    result = Held()
    if root is None:
        return result
    if len(scope) >= 5 and scope[4] != scope[3]:
        return None
    key = (scope[0]["id"], str(root), tuple(map(str, scope[2])), tuple((str(a), str(b)) for a, b in scope[3]),
           tuple(sorted(watermark.items())) if watermark else None)
    if watermark and key in inspector._held:
        return inspector._held[key]
    project = eq("project_id", scope[0]["id"])
    for table, field in SCOPED.items():
        pairs = db_find(
            store,
            table,
            [project, any_of(
                is_not_null(f"{field}.root"),
                is_not_null(f"{field}.worktree"),
                is_not_null(f"{field}.worktree_root"),
            )],
            columns=[
                col(f"{field}.root", "root"),
                col(f"{field}.worktree", "worktree"),
                col(f"{field}.worktree_root", "worktree_root"),
            ],
            distinct=True,
        )
        for name in ("root", "worktree", "worktree_root"):
            values = [pair[name] for pair in pairs if pair.get(name) is not None]
            out = [value for value in values if not inspector._matches(scope, {"metadata": {name: value}})]
            out = [value for number, value in enumerate(out) if value not in out[:number]]  # each value once, whatever it is
            if out:
                result.bad[(table, name)] = out
    path_pairs = db_find(
        store, "sources", [project, is_in("kind", FILE_KINDS), is_not_null("metadata.path")],
        columns=[col("metadata.path", "value"), col("metadata.root", "root"), "uri", "kind"], distinct=True)
    if any(not isinstance(row.get("value"), str) or (not row["value"].strip() and "\x00" not in row["value"]) for row in path_pairs):
        return None
    for row in path_pairs:
        kind = row.get("kind") or "code"
        meta_with_root = {"path": row["value"], **({"root": row["root"]} if row.get("root") is not None else {})}
        if (
            inspector._matches(scope, {"kind": kind, "uri": row.get("uri"), "metadata": meta_with_root}, source=True)
            != inspector._matches(scope, {"kind": kind, "metadata": {"path": row["value"]}}, source=True)
        ):
            return None
    paths = list(dict.fromkeys(row["value"] for row in path_pairs))
    out = [value for value in paths if not inspector._matches(scope, {"kind": "code", "metadata": {"path": value}}, source=True)]
    if out:
        result.bad[("sources", "path")] = out
    uris = [row["value"] for row in db_find(
        store, "sources", [project, is_in("kind", FILE_KINDS), is_null("metadata.path"), is_not_null("uri")],
        columns=[col("uri", "value")], distinct=True)]
    out_uri = [
        value for value in uris
        if not inspector._matches(scope, {"kind": "code", "uri": value, "metadata": {}}, source=True)
    ]
    if out_uri:
        result.bad[("sources", "uri")] = out_uri
    if db_find(
        store,
        "sources",
        [
            project,
            is_in("kind", FILE_KINDS),
            is_null("metadata.path"),
            any_of(
                is_not_null("metadata.relative_path"),
                is_not_null("metadata.evidence_ref"),
                is_not_null("metadata.portable_ref"),
                all_of(
                    is_not_null("uri"),
                    any_of(
                        is_not_null("metadata.root"),
                        is_not_null("metadata.worktree"),
                        is_not_null("metadata.worktree_root"),
                    ),
                ),
            ),
        ],
        columns=("id",),
        limit=1,
    ):
        return None
    if any(not isinstance(value, str) for values in result.bad.values() for value in values):
        return None
    for table in ("sources", "records"):
        out = _checks(result, table)[0]
        if out:
            setattr(result, table, [row["id"] for row in db_find(store, table, [project, any_of(*out)], columns=("id",))])
    out = _checks(result, "nodes")[0]
    if out:  # vertices held by their own root or worktree (a record's); those held by their source are not listed
        result.own = [row["id"] for row in db_find(store, "nodes", [project, any_of(*out)], columns=("id",))]
    if result.sources:  # a held vertex of a record or plan that is in scope still stands for it in the view
        owners = {row["id"] for row in db_find(store, "records", [project], columns=("id",))} - set(result.records)
        names = [*("record:" + identifier for identifier in sorted(owners)),
                 *("plan:" + row["id"] for row in db_find(store, "plans", [project], columns=("id",)))]
        for start in range(0, len(names), 2000):
            result.kept += [row["id"] for row in db_find(
                store, "nodes", [project, is_in("id", names[start:start + 2000]), is_in("source_id", result.sources)],
                columns=("id",))]
    if len(result.sources) + len(result.records) + len(result.own) > HELD_LIMIT:
        return None
    if watermark:
        if len(inspector._held) >= CACHED:
            inspector._held.clear()
        inspector._held[key] = result
    return result


def dropped(store, pid, held):
    """The edges of the scope's sources that join a vertex the scope holds back: the whole read leaves them out.

    A vertex is held back by its own root or worktree (`own`) or by its source, unless it stands in the view for a record
    or plan that is in scope (`kept`). The edges that join one are asked of the database by the identifiers of their ends:
    those of the held sources' vertices, read first (the edge's own `source_id` is not its ends').
    """
    if held.empty or held.dropped is not None:
        return held.dropped or 0
    project, where = eq("project_id", pid), inside(held, "edges")
    found, kept = set(), set(held.kept)
    if held.sources:
        ends = sorted(row["id"] for row in db_find(store, "nodes", [project, is_in("source_id", held.sources)], columns=("id",)))
        held_ends = set(ends)
        for start in range(0, len(ends), 2000):
            for row in db_find(store, "edges", [project, any_of(is_in("from_id", ends[start:start + 2000]),
                                                                  is_in("to_id", ends[start:start + 2000])), *where],
                               columns=("id", "from_id", "to_id")):
                if (row["from_id"] in held_ends and row["from_id"] not in kept) or (row["to_id"] in held_ends and row["to_id"] not in kept):
                    found.add(row["id"])
    for start in range(0, len(held.own), 2000):
        for side in ("from_id", "to_id"):
            found.update(row["id"] for row in db_find(
                store, "edges", [project, is_in(side, held.own[start:start + 2000]), *where], columns=("id",)))
    held.dropped = len(found)  # as long as the scope is remembered, which is as long as nothing was written
    return held.dropped


def totals(store, pid, counted=True, held=None):
    """The counts of the whole graph and the sizes of its groups, summed by the database; the session groups' sources."""
    held = held or Held()
    project = eq("project_id", pid)
    not_held = [any_of(is_null("source_id"), not_in("source_id", held.sources))] if held.sources else []

    def count(table, *where):
        return db_count(store, table, [project, *where, *inside(held, table)])

    def grouped(table, columns):
        return db_group_counts(store, table, columns, [project, *inside(held, table)], count_alias="n")

    def natives(*where):
        """The native vertices the scope keeps, counted by kind: all of them less those of the held sources and the held
        ones of their own (the database counts a source's vertices by its index; a `NOT IN` of them would go over every row)."""
        def by_kind(*more):
            return {row["kind"]: row["n"] for row in db_group_counts(store, "nodes", ["kind"], [project, *where, *more],
                                                                     count_alias="n")}
        kinds = Counter(by_kind())
        queries = [[is_in("source_id", held.sources)]] if held.sources else []
        queries += [[is_in("id", held.own[start:start + 2000]), *not_held] for start in range(0, len(held.own), 2000)]
        for condition in queries:
            kinds.subtract(by_kind(*condition))
        return +kinds  # the kinds with something left

    buckets, sessions, counts = Counter(), {}, {}
    counts["sources"] = counts["records"] = 0
    for row in grouped("sources", ["kind", col("metadata.client", "client"), col("metadata.session_id", "session_id")]):
        if row["kind"] in TRANSCRIPT:
            key = "session:" + str(row.get("client") or "unknown") + ":" + str(row.get("session_id") or "unknown")
            sessions.setdefault(key, []).append(row)
        else:
            key = "sources:" + row["kind"]
        buckets[key] += row["n"]
        counts["sources"] += row["n"]
    for row in grouped("records", ["kind"]):
        buckets["records:" + row["kind"]] += row["n"]
        counts["records"] += row["n"]
    for kind, number in natives(*STANDING_IN).items():
        buckets["native:" + kind] += number
    plans, revisions = count("plans"), {"record_revisions": count("record_revisions"), "plan_revisions": count("plan_revisions")}
    for key, number in (("plans", plans), ("history:record", revisions["record_revisions"]), ("history:plan", revisions["plan_revisions"])):
        if number:
            buckets[key] = number
    if not counted:  # the groups and neighbors routes show no counts
        return None, buckets, sessions
    edges, nodes = db_count(store, "edges", [project]), db_count(store, "nodes", [project])
    if held.sources:
        edges -= db_count(store, "edges", [project, is_in("source_id", held.sources)])
        nodes -= db_count(store, "nodes", [project, is_in("source_id", held.sources)])
    for start in range(0, len(held.own), 2000):  # the ones held by their own root or worktree, not counted with their source
        nodes -= db_count(store, "nodes", [project, is_in("id", held.own[start:start + 2000]), *not_held])
    counts.update(plans=plans, **revisions, nodes=nodes, edges=edges)
    counts.update(display_nodes=sum(buckets.values()),
                  display_edges=counts["edges"] - dropped(store, pid, held) + sum(revisions.values()))
    return counts, buckets, sessions


def _where(table, group, sessions):
    """The conditions that keep the rows of one group, or None when none of this table's rows is in it."""
    if group is None:
        return []
    key = group.removeprefix("group:")
    if table == "nodes":
        return [eq("kind", key.removeprefix("native:"))] if key.startswith("native:") else None
    if table == "records":
        return [eq("kind", key.removeprefix("records:"))] if key.startswith("records:") else None
    if table in ("plans", "record_revisions", "plan_revisions"):
        return [] if key == {"plans": "plans", "record_revisions": "history:record", "plan_revisions": "history:plan"}[table] else None
    if key.startswith("sources:"):
        return [eq("kind", key.removeprefix("sources:")), not_in("kind", TRANSCRIPT)]
    parts = []
    for row in sessions.get(key, []):
        clause = [eq("kind", row["kind"])]
        for field, name in (("metadata.client", "client"), ("metadata.session_id", "session_id")):
            clause.append(is_null(field) if row.get(name) is None else eq(field, row[name]))
        parts.append(all_of(*clause))
    return [any_of(*parts)] if parts else None


def _after(prefix, after):
    """The conditions for the rows whose prefixed identifier sorts after `after`, or None when none does."""
    if after is None:
        return []
    if after.startswith(prefix):
        return [gt("id", after[len(prefix):])]
    return [] if after < prefix else None


def rows_for(store, pid, identifiers, held=None):
    """The rows of the nodes with these identifiers that the scope keeps, as the whole read would hold them."""
    held, rows = held or Held(), {table: [] for table in FIELDS}
    if not identifiers:
        return rows
    for table, prefix in PREFIXES.items():
        found = [identifier[len(prefix):] for identifier in identifiers if identifier.startswith(prefix)]
        if found:
            rows[table] = [row for row in db_find(store, table, [eq("project_id", pid), is_in("id", found)], columns=COLUMNS[table],
                                                  order_by=[asc("id")]) if held.keeps(table, row)]
    # The native vertices of the same identifiers too: a node that stands in for one keeps the place it has in the view.
    rows["nodes"] = [row for row in db_find(store, "nodes", [eq("project_id", pid), is_in("id", list(identifiers))],
                                            columns=COLUMNS["nodes"], order_by=[asc("id")]) if held.keeps("nodes", row)]
    return rows


def select(store, pid, group, after, size, sessions, held=None):
    """`size` node identifiers of the group in order after `after`, and whether more follow.

    The scope's held rows are left out as the rows come, in batches in the order of the identifiers, until a page is full."""
    held, found = held or Held(), []
    for table, prefix in (("nodes", ""), *PREFIXES.items()):
        where, after_where = _where(table, group, sessions), _after(prefix, after)
        if where is None or after_where is None:
            continue
        columns = ["id"] if held.empty else KEEP_COLUMNS[table]
        batch, clause = (size + 1) * (1 if held.empty else 2), after_where
        wanted, kept = size + 1, []
        while len(kept) < wanted:
            rows = db_find(store, table, [eq("project_id", pid), *where, *clause, *(STANDING_IN if table == "nodes" else [])],
                           columns=columns, order_by=[asc("id")], limit=batch)
            kept += [prefix + row["id"] for row in rows if held.keeps(table, row)]
            if len(rows) < batch:
                break
            clause = [gt("id", rows[-1]["id"])]
        found += kept[:wanted]
    found.sort()
    return found[:size], len(found) > size


def page_rows(store, pid, selected, held=None):
    """The rows of the selected nodes and of the edges between them."""
    held = held or Held()
    rows = rows_for(store, pid, selected, held)
    rows["edges"] = [row for row in db_find(
        store, "edges", [eq("project_id", pid), is_in("from_id", selected), is_in("to_id", selected)],
        columns=COLUMNS["edges"], order_by=[asc("id")]) if held.keeps("edges", row)] if selected else []
    return rows


def neighbors(store, pid, node_id, after, limit, groups, sessions, held=None):
    """What the neighbors route answers for one node: (nodes, edges, total, more), or None when the view has no such node.

    The edges of a node are its native edges, the version edges between a record or plan and its revisions, and the
    one `contains` edge from its group; a group's edges are the `contains` edges to its nodes. All in the order of their
    identifiers, which is how a page is cut. When the scope holds rows back, an edge to a vertex held back is not one of
    them: the edges of the node are then read all (as many as its degree, not the graph), each end checked by a request
    for the ends, and the total counts what is left.
    """
    held = held or Held()
    group = {row["id"]: row for row in groups}.get(node_id)
    if group is not None:
        contained, more = [], False
        if after is None or after < "contains:":
            contained, more = select(store, pid, node_id, None, limit, sessions, held)
        elif after.startswith("contains:"):
            contained, more = select(store, pid, node_id, after.removeprefix("contains:"), limit, sessions, held)
        edges = [{"id": "contains:" + identifier, "project_id": pid, "from_id": node_id, "to_id": identifier,
                  "kind": "contains", "structural": True} for identifier in contained]
        nodes = build(pid, rows_for(store, pid, contained, held))[0]
        nodes[node_id] = group
        return [nodes[identifier] for identifier in sorted({node_id, *contained})], edges, group["count"], more
    found, _, buckets = build(pid, {**rows_for(store, pid, [node_id], held), "edges": []})
    if node_id not in found:
        return None
    # The identifiers of the node's edges after `after`, at most one more than a page; the native ones with their rows.
    since = after if held.empty else None  # a scope that holds rows back counts the edges before the cursor too
    project, candidates = eq("project_id", pid), {}
    beyond, cap = [gt("id", since)] if since is not None else [], limit + 1 if held.empty else None
    total = 0
    for side in ("from_id", "to_id"):
        candidates.update({row["id"]: row for row in db_find(
            store, "edges", [project, eq(side, node_id), *beyond], columns=COLUMNS["edges"], order_by=[asc("id")], limit=cap)
            if held.keeps("edges", row)})
        total += db_count(store, "edges", [project, eq(side, node_id)])
    total -= db_count(store, "edges", [project, eq("from_id", node_id), eq("to_id", node_id)])
    for table, prefix, owner in (("record_revisions", "record:", "record_id"), ("plan_revisions", "plan:", "plan_id")):
        if node_id.startswith(prefix):  # the revisions of a record or plan, each with its version edge
            own, revision_scope = eq(owner, node_id.removeprefix(prefix)), inside(held, table)
            after_where = _after("history:revision:" + prefix, since)
            if after_where is not None:
                candidates.update({"history:revision:" + prefix + row["id"]: None for row in db_find(
                    store, table, [project, own, *after_where, *revision_scope], columns=("id",), order_by=[asc("id")], limit=cap)})
            total += db_count(store, table, [project, own, *revision_scope])
    own_edges = ["contains:" + node_id, *(["history:" + node_id] if node_id.startswith("revision:") else [])]
    candidates.update({identifier: None for identifier in own_edges})
    total += len(own_edges)
    if not held.empty:  # the second request: which ends of its native edges the scope keeps
        ends = sorted({row[key] for row in candidates.values() if row is not None for key in ("from_id", "to_id")} - {node_id})
        kept = {*build(pid, {**rows_for(store, pid, ends, held), "edges": []})[0], node_id}
        candidates = {identifier: row for identifier, row in candidates.items()
                      if row is None or (row["from_id"] in kept and row["to_id"] in kept)}
        total = len(candidates)
    ordered = sorted(identifier for identifier in candidates if after is None or identifier > after)
    selected = ordered[:limit]
    # The nodes they join: the node, the other end of each native edge, each revision and the owner of the revision.
    ids = {node_id}
    for identifier in selected:
        row = candidates[identifier]
        if row is not None:
            ids.update((row["from_id"], row["to_id"]))
        elif identifier.startswith("history:"):
            ids.add(identifier.removeprefix("history:"))
    if node_id.startswith("revision:"):
        ids.add(found[node_id]["owner_type"] + ":" + found[node_id]["owner_id"])
    nodes, edges, _ = build(pid, {**rows_for(store, pid, sorted(ids), held), "edges": [row for row in candidates.values() if row is not None and row["id"] in selected]})
    group = "group:" + buckets[node_id]
    chosen = [{"id": identifier, "project_id": pid, "from_id": group, "to_id": node_id, "kind": "contains", "structural": True}
              if identifier.startswith("contains:") else edges.get(identifier) for identifier in selected]
    chosen = [edge for edge in chosen if edge is not None]
    nodes[group] = {row["id"]: row for row in groups}[group]
    return [nodes[identifier] for identifier in sorted({node_id, *[edge[key] for edge in chosen for key in ("from_id", "to_id")]})], \
        chosen, total, len(ordered) > limit
