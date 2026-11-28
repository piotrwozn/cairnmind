"""Full-text search cuts words in the same places on both backends (#581).

ArcadeDB's analyzer keeps `.` or `:` between two letters (and `.` between two digits) inside a word and ends a word
at every other `.`, `:`, `/` and `-`; `_` stays. SQLite's FTS5 kept all of them inside a word, so a word that ended a
sentence (`timeout.`) or stood before a colon (`timeout:`) was never found, and `kebab` did not find `kebab-case`.
The index now holds ``fts_text(text)``. This table is the same search asked of both backends; the last column is
what SQLite answered before the change (the answer of ArcadeDB is the third column, and SQLite answers it now).
Queries are the words the product sends (``terms`` keeps ``\\w+`` only) and the dotted names tests and tools pass whole.
Not in the table, because ArcadeDB reads them as query syntax and answers an error: ``http/2``, ``--``, ``12:30``, ``a:1``.
"""
import sqlite3

from test_storage_contract import contract_store  # noqa: F401
from test_store_both_backends import kind, open_store  # noqa: F401

from cairnmind.storage.sqlite_schema import fts_text, quote_fts5_query

# (text, query, found by ArcadeDB and by SQLite now, found by SQLite before)
TABLE = [
    ("The call hit a timeout.", "timeout", True, False),
    ("Set the timeout: 30 seconds", "timeout", True, False),
    ("see (timeout), [timeout]; 'timeout' \"timeout\"", "timeout", True, True),
    ("foo.bar is a dotted name", "foo.bar", True, True),
    ("foo.bar is a dotted name", "foo", False, False),
    ("foo.bar is a dotted name", "bar", False, False),
    ("foo.bar is a dotted name", "foo bar", False, False),
    ("open src/app/c.py now", "src/app/c.py", True, True),
    ("open src/app/c.py now", "src", True, False),
    ("open src/app/c.py now", "app", True, False),
    ("open src/app/c.py now", "c.py", True, False),
    ("open src/app/c.py now", "py", False, False),
    ("a snake_case name", "snake_case", True, True),
    ("a snake_case name", "snake", False, False),
    ("a kebab-case name", "kebab-case", True, True),
    ("a kebab-case name", "kebab", True, False),
    ("a kebab-case name", "case", True, False),
    ("uses HTTP/2 today", "http", True, False),
    ("uses HTTP/2 today", "2", True, False),
    ("uses HTTP/2 today", "http2", False, False),
    ("release v1.2.3 shipped", "v1.2.3", True, True),
    ("release v1.2.3 shipped", "v1", False, False),
    ("release v1.2.3 shipped", "shipped", True, True),
    ("key:value pair", "key:value", True, True),
    ("key:value pair", "key", False, False),
    ("Zażółć gęślą jaźń. Łódź: miasto", "zażółć", True, True),
    ("Zażółć gęślą jaźń. Łódź: miasto", "jaźń", True, False),
    ("Zażółć gęślą jaźń. Łódź: miasto", "łódź", True, False),
    ("Zażółć gęślą jaźń. Łódź: miasto", "miasto", True, True),
    ("end of sentence...", "sentence", True, False),
    ("end of sentence...", "...", False, False),
    ("a.b.c.d", "a.b.c.d", True, True),
    ("a.b.c.d", "a", False, False),
    ("mix x.1 and a1.b and 1.b end", "x", True, False),
    ("mix x.1 and a1.b and 1.b end", "a1", True, False),
    ("mix x.1 and a1.b and 1.b end", "1", True, False),
    ("at 12:30 pi 3.14 ok", "12", True, False),
    ("at 12:30 pi 3.14 ok", "3.14", True, True),
    ("at 12:30 pi 3.14 ok", "3", False, False),
    ("name a:1 and b_.c and d._e", "b_", True, False),
    ("name a:1 and b_.c and d._e", "d", True, False),
]


def test_the_same_words_are_found_on_both_backends(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project = store.add_project("words", tmp_path)
    wrong = []
    for text in dict.fromkeys(text for text, *_ in TABLE):
        source = store.snapshot(project["id"], f"note://{abs(hash(text))}", text, "note", {})
        with store.transaction() as tx:
            store.backend.insert_document(tx, "chunks", {
                "id": f"chunk-{abs(hash(text))}", "project_id": project["id"], "source_id": source["id"], "text": text,
                "line_start": 1, "line_end": 1, "is_current": True, "metadata": {}})
        record = store.remember(project["id"], {"kind": "decision", "key": f"k{abs(hash(text))}", "content": text},
                                [source["id"]])
        for row_text, query, found, _before in TABLE:
            if row_text != text:
                continue
            chunks = store.backend.search_chunks_fts(project["id"], [query], [source["id"]], 5)
            records = store.backend.search_records_fts(project["id"], [query], [record["id"]], 5)
            if (bool(chunks), bool(records)) != (found, found):
                wrong.append((store.backend.backend_kind, text, query, bool(chunks), bool(records), found))
        if store.backend.backend_kind == "sqlite" and text == TABLE[0][0]:
            for query in ("timeout.", "timeout:", "(timeout)"):  # the punctuation still on the word; ArcadeDB reads it as syntax
                if not (store.backend.search_chunks_fts(project["id"], [query], [source["id"]], 5)
                        and store.backend.search_records_fts(project["id"], [query], [record["id"]], 5)):
                    wrong.append(("sqlite", query))
    assert not wrong


def test_the_last_column_is_what_the_index_of_schema_4_answered():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE old USING fts5(id UNINDEXED, text, tokenize=\"unicode61 tokenchars '_-.:/'\")")
    for text in dict.fromkeys(text for text, *_ in TABLE):
        conn.execute("INSERT INTO old(id, text) VALUES (?, ?)", (text, text))
    wrong = [(text, query) for text, query, _found, before in TABLE
             if bool(conn.execute("SELECT 1 FROM old WHERE old MATCH ? AND id = ?",
                                  ('"' + query.replace('"', '""') + '"', text)).fetchone()) != before]
    assert not wrong


def test_a_word_next_to_punctuation_is_cut_like_arcadedb_cuts_it():
    assert fts_text("end. Next: a/b-c foo.bar key:value 3.14 x.1 v1.2 _a._b") == "end  Next  a b c foo.bar key:value 3.14 x 1 v1.2 _a _b"
    assert quote_fts5_query([fts_text(word) for word in ["timeout.", "kebab-case", "...", " "]]) == '"timeout" OR "kebab case"'


def test_a_restored_store_finds_the_word_that_ends_a_sentence(tmp_path, kind):  # noqa: F811
    store = open_store(tmp_path, kind)
    project = store.add_project("restored", tmp_path)
    source = store.snapshot(project["id"], "note://r", "A retry ends with a timeout.", "note", {})
    with store.transaction() as tx:
        store.backend.insert_document(tx, "chunks", {
            "id": "chunk-r", "project_id": project["id"], "source_id": source["id"], "text": "A retry ends with a timeout.",
            "line_start": 1, "line_end": 1, "is_current": True, "metadata": {}})
    record = store.remember(project["id"], {"kind": "decision", "key": "k", "content": "Decision: the limit is a timeout."},
                            [source["id"]])

    def found():
        chunks = store.backend.search_chunks_fts(project["id"], ["timeout"], [source["id"]], 5)
        records = store.backend.search_records_fts(project["id"], ["decision", "timeout"], [record["id"]], 5)
        return [hit["id"] for hit in chunks], [hit["id"] for hit in records]

    assert found() == (["chunk-r"], [record["id"]])
    backup = store.backup(tmp_path / "backups")
    store.add_project("later", tmp_path / "later")
    store.restore(backup)
    assert found() == (["chunk-r"], [record["id"]])
