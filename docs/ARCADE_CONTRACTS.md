# ArcadeDB migration contract: source of truth

Backend contracts below remain in force. DevBrain 0.3 adds the workflow contracts in
[V03_CONTRACTS.md](V03_CONTRACTS.md): schema 2, portable payload 3 and unchanged
checksummed backup envelope 1.

ArcadeDB 26.12.1 (Apache 2.0), native Java 21 server, is the server 1.x engine (alongside embedded SQLite as the zero-service local 1.x storage backend, with lossless migration via `cairnmind migrate`).
Settings fields exist: `arcade_url` (loopback http default 2480), `arcade_user`,
`arcade_password` (secret in 0600 config), `arcade_database` (derived per-data-dir hash),
`arcade_version` 26.12.1. Test fixture root sets `CAIRNMIND_ARCADE_URL`/`PASSWORD` with an
actual shared test engine; each temporary data-dir derives its own isolated DB.

Access rules (#72, `database_credentials.py`, checked by `ArcadeClient.__init__`): http only on
127.0.0.1, localhost and ::1; https on any host, always with certificate and host name verification
(the PEM file `arcade_ca_file`, or else OpenSSL's default authorities, which SSL_CERT_FILE and
SSL_CERT_DIR replace when set; there is no switch to turn it off). On a host
that is not loopback the user root and an empty password are refused. Only plain http on loopback is
started by Cairnmind (engine.is_managed_url): for any other address ensure_engine reports why the
server cannot be reached and never writes a password under data_dir/arcade. The release pin applies
to a server on another host too: Store refuses a server that is not 26.12.1. The password comes from
CAIRNMIND_ARCADE_PASSWORD (the first spelling that is not empty), then the file `arcade_password_file` (absolute path, regular file of the
user, mode 0600, not a link; or a mounted Kubernetes secret, followed only in the kubelet's layout
NAME -> ..data/NAME, ..data -> ..<time>, to a regular file of the user that group and others cannot
read, #211), then config.json for loopback only. Settings.save never writes a value
load took from the environment or a file. `cairnmind db create-user --admin-password-file F` signs in
once as root, creates the database and the user `arcade_user` in the group admin of that database only.
The managed local engine keeps root and its config.json password.

## HTTP DAL (`arcade.py` and `engine.py`)

`ArcadeError(RuntimeError)` for API/server failures, no secret-bearing URLs/logs.
`ArcadeClient(settings)` is side-effect free. `ensure_database()` creates configured
database if absent. `query(sql, params:dict|None=None)->list[dict]` uses READONLY GET
query endpoint (or command readonly if API requires), returns clean result rows;
`command(sql,params=None)->list[dict]` uses POST command. No positional `?` syntax.
`transaction()` context manager yields session client with same query/command and
native `/begin` -> `arcadedb-session-id` -> `/commit` or `/rollback`; retries not implicit.
Result properties `@rid`/`@type` preserved in raw query output, public `Store` methods strip
internal properties if desired. API parameter values are JSON native dict/list/bool,
not JSON strings. Clients open short HTTP calls, local `trust_env=False`; HTTPBasic auth.
`server_info()` authenticated server status. `ensure_engine(settings)` autostarts
already-installed local managed engine; no automatic downloads. `Store` constructor calls
`ensure_engine` then `client.ensure_database`. Diagnostics never autostart/download.
`Store.open_readonly(settings)` (read-only CLI commands) starts no engine, creates no
database and runs no DDL: it requires config.json, a reachable engine of the pinned
release, the database, schema_version 4 and the journal_state row, else StoreNotReady
names the command to run. Its commands and non-SELECT queries are refused and its
transactions take no writer lock and are rolled back. Such a transaction is not a
snapshot (REPEATABLE_READ is per page), so a read of several queries goes through
`Store.read_consistently(read, kinds)`: journal head before and after; when it moved,
the events in between (at most 500 looked at) repeat the read only if one concerns its
project or no project and a kind it reads (`cli.READ_KINDS`). Up to 3 attempts, then
StoreBusy instead of a mixed result. Jobs, sessions and other projects never repeat it.

## Store

Keep public methods from [CONTRACTS.md](CONTRACTS.md), plus `query`, `command`, `transaction`
delegation. The legacy `connect()` SQLite helper is removed from the ArcadeDB path (embedded SQLite uses `SQLiteBackend` behind the same sealed `StorageBackend` contract).

Native document types exact names:
projects,project_roots,sources,chunks,records,record_revisions,jobs,embeddings,
import_cursors,ingestion_inbox,vector_indexes. Native graph VERTEX type `nodes`, EDGE type `edges`.
Schema 2 adds plans,plan_revisions,plan_requests,worktree_states,sessions,
resume_packets,resume_acks,session_events,check_runs; Schema 3 adds memory_settings,
memory_snapshots,memory_imports,memory_bindings; Schema 4 adds journal_state,
journal_events (plus internal `devbrain_meta` for schema migrations and dynamic
`vector_<hash>` document types for HNSW indexes). Legacy task groups do not
implicitly become managed plans, and historical reports do not become machine runs.
Public field names same as old schema but JSON properties are real maps/lists;
is_current is BOOLEAN. Chunk IDs deterministic string UUID/hash (not integers).
Only a current source has chunks: the transaction that replaces or deactivates a source
deletes its chunks and vectors, and keeps the source row with its content and sha256.
Native graph records use public id/from_id/to_id props plus native @rid and in/out.

Storage supplies `upsert_node(node:dict,tx=None)` / `upsert_edge(edge:dict,tx=None)`
(actual native edges with native RID endpoints). Do not REPLACE vertex records and
destroy edges; update native vertex existingRID. Idempotent unique id indexes.
Caller node fields id,project_id,kind,label,source_id,metadata; edge fields
id,project_id,from_id,to_id,kind,source_id,status. Source IDs remain strings.

Lookup indexes (`store.LOOKUP_INDEXES`, not unique, nulls skipped): by `source_id` on chunks, nodes, edges and
embeddings, by `from_id` and `to_id` on edges, by `chunk_id` on embeddings, `sources.uri`, `record_revisions.record_id`,
`check_runs.task_id`, `session_events.session_id`, `resume_packets.session_id` and, since set 2 (#408), `nodes.kind`.
`devbrain_meta` `lookup_indexes` records the set the database has (`LOOKUP_INDEX_SET`; 0.12.0 wrote 1, which is also what
0.12.0 writes back when it opens a store of set 2). Only the writer declares and builds them, at its start, with every
statement waiting up to `LOOKUP_INDEX_WAIT` (600 s) because the engine drops a build whose client gave up; nothing is
recorded until all exist, and a start that finds the recorded set sends no lookup-index DDL. A build that fails is printed to stderr and tried again at the next start. A reader and a 0.12.0 client build and drop
none. A read that would use a missing index is the same read, slower.
On SQLite the earlier lookup indexes are made by `CREATE INDEX IF NOT EXISTS` in `init_schema`. Adding `idx_nodes_kind` on `nodes(kind)` (#408) bumped `SQLITE_SCHEMA_VERSION` from 5 to 6 (`storage/sqlite_schema.py`): when a writer opens a store of version 5 or older, it backs the database up to `state.db.pre-vN.bak` and builds the missing index without rebuilding the full-text tables from v5, while a read-only open of an older store refuses until `cairnmind init` upgrades it (and SQLiteBackend opened directly in `read_only=True` at version 5 builds nothing and reads the same rows, slower).

`list_records`,get_source,resolve_project return plain field dictionaries with metadata
already decoded, source_ids list. Remember task gates/version history and leases use
native transactions with a per-datadir process lock for coordinated local writers.
Task source/dependency validation and optimistic conflicts preserved.

Connect-only mode (#68, `database_mode.py`). An installation is connect-only when `arcade_connect_url`
(CAIRNMIND_ARCADE_CONNECT_URL) is set, which then replaces `arcade_url` as the address at load and is
never written over the stored `arcade_url`, or when `arcade_url` is not plain http on loopback.
Otherwise it is managed, as before. Two different addresses in CAIRNMIND_ARCADE_URL and
`arcade_connect_url` are a settings problem that `ArcadeClient` refuses.
- `engine.install_engine`, `start_engine` and `stop_engine` raise `ConnectOnly` (an ArcadeError) and do
  nothing; `stop_engine` still stops a process recorded in `arcade/process.json` of this data directory.
  `ensure_engine` sends one request (`GET /api/v1/server`) and never starts anything. `engine_status`
  has `mode` (`managed`|`connect`); in connect mode it has `host`, `user`, `database`, `transport`,
  `supported_versions` and, for an unsupported server, `problem`, and no `installed`, `java` or
  `managed_java`.
- `database_mode.supported_versions(settings)` is the pinned `arcade_version` alone. A server of another
  version is refused by `ensure_engine` and `store_readonly.check_ready` before any read or write.
- `ArcadeClient.ensure_database` only checks that the database exists; a missing one is an ArcadeError
  naming `cairnmind db create-user`, the one path that creates it (the administrator client).
- `Settings.load(create=True)` generates no database password. On loopback a connect-only client without
  a password is refused before a request; for another host the rules of #72 apply unchanged.
- A transport failure is reported as `ArcadeDB at URL is unavailable ... starts no engine of its own`,
  and HTTP 401 adds that the user may not exist yet. A write is never sent twice.
- No file lock of the data directory guards the database between machines; the declared writer below
  does. `tests/test_connect_only_network.py` cuts the connection during indexing, a restore, a schema
  upgrade and the creation of a store: only whole transactions remain, and running the command again
  completes it.

One declared writer per store (#70, `store_writer.py`). The file locks (database-writer.lock,
service.lock, the ingestion and configuration locks) serialise writers on one machine only, so a
database names the one installation that writes it; no database leases are kept.
- Installation: `data_dir/installation.json` (0600) holds a random `installation_id` and `bound_to`,
  a SHA-256 of the machine identity (/etc/machine-id, else the host name), the data directory's
  absolute path and its inode. A copy of the directory (another machine, another path, a restore
  onto a new filesystem) does not match: it gets a new id at once and keeps the old one as
  `copied_from`. The host name is a label only.
- Writer: row `devbrain_meta` `name='writer'` {installation_id, host, since, history (last 20:
  installation_id, previous, host, at, how first|takeover|repair, note)}; the same id in the journal head
  `journal_state` `id='current'` field `writer` (with `writer_change`, see below). The first installation that opens a database without
  the row claims it (also a store of an earlier release), so a local store changes nothing for anyone.
- Every other installation's `Store(path)` opens read-only (`not_writer` says why, `read_only` is
  true): reads work, writes raise `StoreNotWriter` (a ValueError naming the writer and the command),
  no schema statement or upgrade runs, `claim_job` refuses, and the service does not start.
- Fence: JournalTransaction.flush already reads and updates the head in every committing change;
  it refuses the commit when the head names another writer (`StoreWriterLost`; after that every write
  of the store reads the writer row first and is refused while it names another installation, so a
  takeover back on this installation lets the same store, and a running service, write again without
  a restart). A transaction that read the head before a takeover fails on commit
  with the engine's concurrent-change error. Writes outside the journal (Store.command DDL, restore)
  read the writer row and the head first and are refused when either names another installation.
  Row and head are read outside a transaction, the row once more after the head (a transaction is not
  one view of two records: a record it reads for the first time shows the latest commit), so a
  takeover between the reads is not taken for a broken store; `store writer`, `doctor` and `status`
  read them the same way. Restore and a journal reset keep the writer in the head.
- `cairnmind store takeover --yes [--note]` (a person, never a coding session) rewrites both, appends
  the change to the history and returns the jobs the previous writer was running to pending. It also
  works when this release cannot read the store as a reader (schema of another release, no journal
  head): the writer row moves first, then the store is opened as its writer; a reader's other commands
  on such a store name the writer and the takeover command.
  `cairnmind store writer`, `doctor --json` (`store_writer`) and `status` (`writer`) report the role:
  writer, reader, lost, none or unknown.
- Two claims or takeovers at once: each is one transaction that reads the head, then the writer row,
  writes the row and names itself in the head. ArcadeDB 26.12.1 finds a conflict per record, at
  commit, and only for a record the transaction really changed: an UPDATE that sets the values the
  record already has in the transaction's view is dropped (it reports count 1, writes nothing and
  never conflicts), and a WHERE clause is evaluated on that view, so a compare-and-set does not
  help. Every stamp of the head therefore also writes `writer_change`, a new random value, so the
  head always changes: of two overlapping transactions the second commit fails whole (the command
  says so and is run again), or it started after the first and commits on top with both records its
  own. Row and head never name different installations. The head also changes with every journaled
  write of the writer (`seq`), so a takeover that overlaps one is refused in the same way, with
  nothing changed; the refusal names both causes, and against a writer that keeps writing it can
  come more than once.
- A store left with row and head apart by a build before that rule: `store writer`, `doctor` and
  the role in `status` add `head_writer` and `problem`. Data is committed only by the installation
  the head names, and only from a process that was already running (a new one opens as a reader,
  because the row names the other). The installation the row names is not opened read-only, but
  every write of it is refused with the same text, in a running process and in a new one, and a new
  process runs no schema statement or upgrade. Schema statements are refused on both until the
  repair. Opening a store never repairs it; `store takeover --yes` on either installation does (on
  the one the row names: history entry `how: repair`, result `repaired`).
- Not fenced: a job claimed before a takeover runs on in the previous writer until it tries to store
  its result (bounded by its lease and model timeout); files that process writes outside the
  database; installations of a release before #70, which do not check the writer.

Additional Store methods:
- `cache_stamp(project_id)->str` changes on current sources, records version/status and deletions
- `recent_job_errors(project_id=None,limit=10)->list`
- `retry_jobs()->None`
- `missing_embeddings(namespace,project_id=None)->list[{id:chunk_id,project_id}]`
- `embed_jobs.repair_embed_jobs(store,rows,namespace)->None` resets a completed job only while its chunk has no vector
- `delete_embeddings(project_id)->None`
- export/backup restore: portable JSON/zip artifact includes sources/revisions/cursors/jobs,
  native graph reconstructed via helpers on restore, credentials excluded, transactional
  snapshot export; native engine backup optional extra. Choose `.cairnmind.json.gz` backup (`.devbrain.json.gz` up to 0.9.0)
  default and validate manifest/hash before destructive restore. Backups remain source complete: every source
  with its full text and hash. They carry no vectors (#187, owner's decision of 15 November 2026): `embeddings`
  and `vector_indexes` are written as empty arrays and `vector_data` as an empty object, in every kind of backup
  (daily, `cairnmind backup`, `before-schema-*`, `before-restore-*`) and in `Store.export`, with the format
  number 5 kept. That is a legal format 5 file (a store with no embeddings wrote it before), so every earlier
  restore reads it and rebuilds by itself. Restore still loads the vectors of a file that carries them.
  When the restored store holds no `embeddings` row, `Store.restore` sets, in its last transactions, each
  completed `embed` job of a current chunk back to pending and sets `Store.embed_jobs_requeued` to their number
  (None when the backup brought vectors); `restore_claims.checked_restore` adds the number
  (`embed_jobs_requeued`) and one sentence in English and Polish to the output of `cairnmind restore` and
  `cairnmind setup local --backup` (one job per chunk, so the number is of chunks without a vector, apart from
  jobs held back from a remote embedding server). Until the jobs are done, `Retriever.search` with a query vector
  warns: that vectors are not ready while no index exists for the namespace, and, once the first chunk is embedded,
  that vectors are still being built, with the number of embed jobs left, or, with none pending, that vectors are missing
  for the current chunks whose embed job failed (`retry-jobs`); the text ranking answers. `retrieval.last_warnings` keeps
  these warnings when an answer cuts its warnings to the last few.
- whole-database backup (`Store.backup`, the daily backup and the `before-*` safety copies, `store_backup.py`, #196):
  written as a stream inside one transaction under the writer lock. Each type is streamed across its
  schema buckets in direct record id batches (`SELECT FROM [#bucket:offset, ...]`, using `FetchFromRidsStep`
  instead of full-type scans or `ORDER BY @rid`, with fallback to `WHERE @rid > :rid ORDER BY @rid LIMIT n`
  only when bucket metadata is absent), each row serialized
  with `json_text`, hashed and compressed as it comes; Python memory stays bounded by a page, not by the store.
  The file is unchanged: envelope 1, keys in `json_text` order (`format`, `payload`, `sha256`, `version`),
  the bytes the in-memory writer produced, so every earlier restore reads it. It is written under a temporary
  `.cairnmind-backup-*` name in the destination folder while the transaction is open, then synced and moved
  into place only after the transaction commits, so a failed commit leaves no file (the before-schema copy
  is the exception: its read-only transaction ends after the move, and a failure there stops the migration
  before any change). A partial file left by a killed process has no gzip trailer and is refused; the store
  size view counts it under other backups and the service removes it once it is a day old.
- restore (`Store.restore`, `backup_reader.py`, #196): reads the same envelope 1 in pieces, never whole. A
  first pass walks the document one row at a time with the standard library decoder, recomputes the checksum
  over the rows serialized with `json_text`, and keeps only a bounded index (project ids; for sources, nodes
  and records the id and the fields the cross references use, and whether the source hash was right). A
  second pass checks every cross reference against it. Only then is the before-restore copy made, the mark
  of an unfinished restore written (`restore_staged.py`, #362: a row `restore_unfinished` of `devbrain_meta`, which
  no backup carries and no restore deletes) and the store changed; the old rows are deleted and the backup's written in
  transactions of at most 5,000 rows, 8 MiB of text or 5 seconds open (the engine holds a transaction's pages in its
  heap until the commit), with the writer lock held from the mark to its removal. The inserts read the file three
  more times (documents, then vertices, then edges and
  the vectors a file carries, none in a file of 0.13.0) in those transactions, and, without the person's workspace (#214,
  `restore_claims.py`), rewrite each confirmed record's and revision's confirmation mark into the backup's
  claim and a project's accepted record kinds into withdrawn ones as the rows are inserted, and write the rows in groups (`restore_groups.py`, #219): a
  document or vector group is one `INSERT ... CONTENT :rows` of one type, at most 250 rows or about 1 MiB of
  JSON text; vertices and edges go per project through `prefetch_graph` and `write_graph` (#167), with the
  checks of `upsert_node` and `upsert_edge`, in groups with the same two limits, and at most 1,000 graph rows
  or about 4 MiB of their JSON text held across projects; a second copy of a vertex or edge id starts a new group, so it
  updates the first as row by row did. A group the engine stores only in part fails the restore. Every
  check, its order and its message are those of
  `Store._validated_backup`, which still loads the rare file that is valid JSON in a layout no writer
  produced (keys out of sorted order or repeated, a document that is not an object). Each later pass compares
  a digest of the bytes it read with the first pass, so a file changed during a restore is refused and the
  restore fails. Some structural checks still run only while the rows are written, after the deletes,
  as in 0.10.0: those of `upsert_node` and `upsert_edge`, a vector entry that is not a list or a vector row
  that is not an object, and repeated ids that hit a unique index. A failure at any of those points is no longer undone by one
  rollback, as the one transaction of 0.12.0 was: the store is put back from the `before-restore-*` copy (checked
  by its SHA-256, written back without claims) and the mark removed, and the error says so. A restore that is
  cut off (a killed process, a cut connection) or whose undo failed too leaves the mark, and every opening of the
  store but a restore is refused until a restore finishes; when the mark cannot be read, nothing is put back. Python memory
  is bounded by the largest row (or the groups held: one of documents, about 4 MiB of graph rows) plus the
  index; the engine holds one bounded transaction, never the whole restore. Requests: every one waits at
  most `REQUEST_TIMEOUT` (30 s), and so does a commit, except those of the restore and of its undo: the transactions
  of `restore_staged` (the mark, the deletes, the staged writes, the removal of the mark) pass
  `RESTORE_COMMIT_TIMEOUT` (120 s, `arcade.py`) to `Store.transaction(commit_timeout=...)`. `store prune-backups`
  keeps the copy the mark names (`store_prune.named_by_a_restore`, read with `restore_staged.unfinished`).

## Ingestion

Use native named-parameter ArcadeSQL inside the ArcadeDB backend layer (no SQLite compatibility queries on this path). Callers above `Store` use typed DAL helpers rather than raw `query`/`command`/`transaction` (`tests/test_storage_dal_guard.py`). Ensure chunks atomic in native
transaction; deterministic public IDs and per-source line metadata; queues after commit.
Native graph replace only managed code relation kinds, preserve record provenance.
Inbox/cursors use native document properties. No `json_extract`, no `INSERT OR REPLACE`,
no `rowid`/`PRAGMA`/blob vectors on the ArcadeDB path.

## Retrieval

FTS native index on `chunks.text` (name chosen/documented via Store). Native vector
LSM_VECTOR/HNSW index: retrieval owns lazy DDL and native query with names isolated by
project + embedding model digest + dimension. Store `embeddings` can retain canonical vectors
as float arrays and metadata and separate native index document types as rebuildable
derived data; no Python linear cosine scan or sqlite-vec on ArcadeDB.
Graph traversal must execute via native graph `both()`/`TRAVERSE`/`MATCH` with bounded params,
and hydrate evidence with sources current/status filters; no whole-graph load + BFS in Python.
Public tools and output budgets unchanged. Agent `record_history` scopes and reads via `db_find` and `Store.record_history` (`src/cairnmind/agents/agent_tools_query.py`).

## Tests

`tests/conftest.py` starts the pinned Java server once with isolated data and a
shared test password environment; `tmp_path` Store data-dir maps to an isolated DB. Test mutations
use `store.command`/`query`, and tests assert actual FTS/vector/native-edge traversal. CLI clients
and Ollama remain mocked (no vendor model sessions). Ephemeral ports are allocated dynamically.
