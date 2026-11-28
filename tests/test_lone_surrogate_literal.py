"""A string literal with a lone surrogate ("\\ud800") no longer stops the indexer (#576).

The hash of a symbol's body (``symbol_body_hash``) is made of the evaluated string literals of its source, and
Python evaluates "\\ud800" to a str that plain UTF-8 cannot encode. The one rule: the hash is taken over the text
encoded as UTF-8 with ``surrogatepass``, which writes a lone surrogate as its own three bytes and every other
character exactly as before, so no file without such a literal changes its hash (and no stored symbol looks changed).
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from test_storage_contract import contract_store  # noqa: F401 - a fixture: both backends

from cairnmind.memory.symbol_anchor import NORM_VERSION, normalize_symbol_tokens, symbol_body_hash
from cairnmind.scip.ingest import index_project
from cairnmind.scip.parsing import _language, _walk, analyze_code

REPOSITORY = Path(__file__).resolve().parents[1]
LONE = 'def lone():\n    return "\\ud800"\n\n\nclass Holder:\n    mark = b"\\xff" + "\\udfff"\n'


def _old_hash(node, language: str) -> str:
    """The hash before #576: the same payload, plain UTF-8."""
    payload = f"v{NORM_VERSION}\x1f{language}\x1f" + "\x1f".join(normalize_symbol_tokens(node, language))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def test_a_symbol_with_a_lone_surrogate_literal_has_a_body_hash():
    symbols = {item["name"]: item for item in analyze_code(Path("lone.py"), LONE)["symbols"]}
    hashed = {name: item["body_hash"] for name, item in symbols.items() if "body_hash" in item}
    assert set(hashed) == {"lone", "Holder"} and all(len(value) == 64 for value in hashed.values())
    other = analyze_code(Path("lone.py"), LONE.replace("ud800", "ud801"))["symbols"][0]
    assert other["body_hash"] != symbols["lone"]["body_hash"]  # the literal counts, as any other literal does
    assert analyze_code(Path("lone.py"), LONE)["symbols"][0]["body_hash"] == symbols["lone"]["body_hash"]  # and is stable


def test_the_hash_of_every_symbol_without_a_lone_surrogate_is_what_it_was():
    # Existing stores keep their symbols: over a sample of the repository's own files (every eighth Python file of
    # src and tests, and the TypeScript and JavaScript files of the website) each symbol hashes as before the rule.
    from tree_sitter import Parser
    files = sorted((REPOSITORY / "src").rglob("*.py"))[::8] + sorted((REPOSITORY / "tests").glob("test_*.py"))[::8]
    files += sorted(path for pattern in ("*.ts", "*.tsx", "*.js") for path in (REPOSITORY / "website").rglob(pattern)
                    if "node_modules" not in path.parts)[:20]
    checked = 0
    for path in files:
        language = {".py": "python", ".ts": "typescript", ".tsx": "tsx", ".js": "javascript"}[path.suffix]
        content = path.read_bytes().decode("utf-8")
        if "\\ud" in content.lower():
            continue  # a file that writes such a literal is the very case of the rule
        tree = Parser(_language(language)).parse(content.encode("utf-8"))
        for node in _walk(tree.root_node):
            if node.type in ("function_definition", "class_definition", "function_declaration", "method_definition"):
                assert symbol_body_hash(node, language) == _old_hash(node, language), path
                checked += 1
    assert checked > 300


def test_a_lone_surrogate_and_its_replacement_character_do_not_share_a_hash():
    plain = analyze_code(Path("a.py"), 'def f():\n    return "\\ufffd"\n')["symbols"][0]["body_hash"]
    lone = analyze_code(Path("a.py"), 'def f():\n    return "\\ud800"\n')["symbols"][0]["body_hash"]
    assert plain != lone


def test_a_file_with_the_literal_is_indexed_searched_exported_and_restored(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "lone.py").write_text(LONE, encoding="utf-8")
    (repo / "plain.py").write_text("def plain():\n    return 1\n", encoding="utf-8")
    for command in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@localhost",
                                                   "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x"]):
        subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True)
    project = store.add_project("lone", repo)
    report = index_project(store, project["id"])
    assert report["errors"] == [] and report["files"] == 2, report

    def held():
        rows = store.export(project["id"])
        sources = {row["id"]: row for row in rows["sources"] if row.get("is_current") and row["uri"].endswith("lone.py")}
        chunks = [row for row in rows["chunks"] if row["source_id"] in sources]
        nodes = [row for row in rows["nodes"] if row.get("source_id") in sources and row.get("label") == "lone"]
        hits = store.backend.search_chunks_fts(project["id"], ["lone"], list(sources), limit=5)
        return len(sources), len(chunks), len(nodes), len(hits)

    before = held()
    assert before[0] == 1 and before[1] >= 1 and before[3] >= 1, before
    path = store.backup(tmp_path / "lone.cairnmind.json.gz")
    store.restore(path)
    assert held() == before
