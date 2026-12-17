"""Verify that the product website stays synced with canonical repository docs and excluded from Python packages (#251)."""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEBSITE = ROOT / "website"


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def test_website_excluded_from_python_package():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    hatch_build = data.get("tool", {}).get("hatch", {}).get("build", {})
    excludes = hatch_build.get("exclude", [])
    assert "website" in excludes, "website must be excluded from [tool.hatch.build] (sdist & wheel)"

    wheel_packages = hatch_build.get("targets", {}).get("wheel", {}).get("packages", [])
    assert wheel_packages, "wheel packages list must be explicit"
    assert not any("website" in pkg for pkg in wheel_packages)


def test_website_install_commands_match_repo_docs():
    install_data = json.loads((WEBSITE / "src" / "data" / "install.json").read_text(encoding="utf-8"))
    readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
    install_doc = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    combined_docs = readme_text + "\n" + install_doc

    commands: list[str] = []
    commands.extend(install_data["quickTry"]["commands"])
    commands.extend(install_data["quickTry"].get("localCommands", []))
    commands.extend(install_data["firstProjectFlow"])
    for platform in install_data["platforms"]:
        commands.extend(platform["prereqCommands"])
        commands.extend(platform["installCommands"])
        commands.extend(platform["manualCommands"])

    assert len(commands) >= 15
    missing = [cmd for cmd in commands if cmd not in combined_docs]
    assert missing == [], f"Website install commands drifted from README.md / docs/INSTALL.md: {missing}"


def test_install_guide_leads_with_sqlite_quickstart_and_no_stale_versions():
    install_doc = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    assert "## Quickstart (SQLite" in install_doc
    assert "## Advanced / Full Stack" in install_doc
    assert install_doc.index("## Quickstart (SQLite") < install_doc.index("## Advanced / Full Stack")
    assert "cairnmind init --backend sqlite" in install_doc
    assert "uvx cairnmind try" in install_doc
    assert "cairnmind-0.12.0" not in install_doc
    assert "cairnmind-0.13.0" not in install_doc
    assert "uvx --from" not in install_doc

    repo_meta = (WEBSITE / "src" / "lib" / "repoMeta.ts").read_text(encoding="utf-8")
    assert "'0.13.0'" not in repo_meta

    faq_ts = (WEBSITE / "src" / "data" / "faq.ts").read_text(encoding="utf-8")
    assert "Stable 1.0, not a preview" in faq_ts
    assert "**" not in faq_ts, "faq.ts renderInlineCode only parses backticks, not Markdown bold"


def test_website_benchmarks_trace_to_evaluation_docs():
    bench = json.loads((WEBSITE / "src" / "data" / "benchmarks.json").read_text(encoding="utf-8"))
    eval_doc = (ROOT / "docs" / "EVALUATION.md").read_text(encoding="utf-8")
    results_doc = (ROOT / "docs" / "evaluation" / "RESULTS.md").read_text(encoding="utf-8")
    combined = eval_doc + "\n" + results_doc

    for token in (
        "qwen3.5:9b",
        "qwen3-embedding:0.6b",
        "ArcadeDB 26.11.1",
        "26.12.1",
        "RTX 4080 Super",
        "29%",
        "20 of 21",
        "24",
        "cairnmind-qwen35-4b-v3",
        "cairnmind-nli-deberta-v3-base-v3",
        "99.33%",
        "0.9918",
        "litestar-org/litestar",
        "v3.0.0b0",
        "7c307d3abb50",
        "gemini-4-neon-medium",
        "100.0%",
        "91.7%",
        "289.64",
        "430",
        "462",
        "-6.9%",
        "156",
        "180",
        "-13.3%",
        "1,992,934",
        "2,471,831",
        "-19.4%",
        "58,430",
        "65,605",
        "-10.9%",
        "317,855",
        "322,635",
        "-1.5%",
        "-8.0%",
        "699.29",
        "651.79",
        "+47.50",
        "16/20",
        "create_test_client",
    ):
        assert token in combined, f"Expected evaluation token {token!r} in docs/EVALUATION.md or RESULTS.md"

    for row in bench["releaseGateTable"]:
        base_cmd = " ".join(row["command"].split()[:3])  # e.g. 'cairnmind eval run'
        assert base_cmd in eval_doc, f"Benchmark command {base_cmd!r} not documented in docs/EVALUATION.md"

    assert _normalize_ws(bench["environment"]["chatModel"]).startswith(
        "hf.co/cairnmind/cairnmind-qwen35-4b-v3-gguf:Q4_K_M"
    )
    assert "ArcadeDB 26.12.1" in bench["environment"]["engine"]
    assert "create_test_client" in bench["abLitestarAgy"]["scopeNote"]
    assert "16/20" in bench["abLitestarAgy"]["scopeNote"]
    assert len(bench["fineTunedModels100"]["comparisonTable"]) >= 4
    assert len(bench["nliVerifier100"]["comparisonTable"]) >= 4
    assert bench["abLitestarAgy"]["repo"] == "litestar-org/litestar"
    assert bench["abLitestarAgy"]["version"] == "v3.0.0b0"
    assert bench["abLitestarAgy"]["commit"] == "7c307d3abb50"
    assert "289.64 s" in bench["abLitestarAgy"]["oneTimeIndexSeconds"]
    assert len(bench["abLitestarAgy"]["metrics"]) == 8
    assert len(bench["abLitestarAgy"]["tasks"]) == 4
    ab_json_str = json.dumps(bench["abLitestarAgy"])
    for token in (
        "100.0%", "91.7%", "430", "462", "-6.9%", "156", "180", "-13.3%",
        "1,992,934", "2,471,831", "-19.4%", "58,430", "65,605", "-10.9%",
        "317,855", "322,635", "-1.5%", "-8.0%", "699.29 s", "651.79 s", "+47.50 s",
    ):
        assert token in ab_json_str, f"abLitestarAgy JSON missing canonical token {token!r}"

    ab_card_src = (WEBSITE / "src" / "components" / "astro" / "AbBenchmarkCard.astro").read_text(encoding="utf-8")
    assert "ab.metrics.slice" not in ab_card_src, "Homepage AbBenchmarkCard must display all 8 A/B metrics without slicing"
    assert "const rows = ab.metrics;" in ab_card_src
    assert "{!compact && (" in ab_card_src
    compact_section, _sep, _rest = ab_card_src.partition("{!compact && (")
    assert "ab.oneTimeIndexSeconds" in compact_section, "One-time index time must render in compact mode too"

    index_src = (WEBSITE / "src" / "pages" / "index.astro").read_text(encoding="utf-8")
    benchmarks_src = (WEBSITE / "src" / "pages" / "benchmarks.astro").read_text(encoding="utf-8")
    assert "AbBenchmarkCard compact={true}" in index_src
    assert "AbBenchmarkCard compact={false}" in benchmarks_src
    assert "100.0% reuse vs 91.7%" in benchmarks_src

    search_idx_src = (WEBSITE / "src" / "pages" / "search-index.json.ts").read_text(encoding="utf-8")
    for token in (
        "v3.0.0b0", "100.0%", "91.7%", "430", "462", "-6.9%", "156", "180",
        "-13.3%", "1,992,934", "2,471,831", "-19.4%", "58,430", "65,605", "-10.9%",
        "317,855", "322,635", "-1.5%", "699.29", "651.79", "289.64", "16/20", "create_test_client",
    ):
        assert token in search_idx_src, f"search-index.json.ts missing {token!r}"

    og_src = (WEBSITE / "scripts" / "generate-og.mjs").read_text(encoding="utf-8")
    assert "100.0% reuse" in og_src and "-19.4% cache" in og_src and "-13.3% tools" in og_src


def test_website_contract_fixtures_exist():
    contracts_ts = (WEBSITE / "src" / "lib" / "contracts.ts").read_text(encoding="utf-8")
    referenced = re.findall(r"readFixture\(['\"]([^'\"]+)['\"]\)", contracts_ts)
    assert len(referenced) >= 5
    fixtures_root = ROOT / "tests" / "fixtures" / "contracts"
    for rel in referenced:
        target = fixtures_root / rel
        assert target.is_file(), f"Missing frozen contract fixture referenced by website: {rel}"
        parsed = json.loads(target.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)


def test_website_seo_and_ai_crawler_files_present():
    robots = (WEBSITE / "public" / "robots.txt").read_text(encoding="utf-8")
    for token in (
        "GPTBot",
        "OAI-SearchBot",
        "ClaudeBot",
        "PerplexityBot",
        "Google-Extended",
        "sitemap-index.xml",
    ):
        assert token in robots, f"robots.txt missing {token}"

    llms = (WEBSITE / "public" / "llms.txt").read_text(encoding="utf-8")
    assert "https://github.com/piotrwozn/cairnmind" in llms
    assert "https://cairnmind.dev/docs/" in llms

    llms_full_src = (WEBSITE / "src" / "pages" / "llms-full.txt.ts").read_text(encoding="utf-8")
    assert "cairnmind try" in llms_full_src
    assert "uvx cairnmind try" in llms_full_src
    assert "cairnmind-0.13.0-py3-none-any.whl" not in llms_full_src
    assert "Historical 0.13.0 9B gate" in llms_full_src
    assert "## Release 0.13.0 Performance" in llms_full_src
    assert "16/20" in llms_full_src and "create_test_client" in llms_full_src
    for token in (
        "v3.0.0b0", "7c307d3abb50", "100.0%", "91.7%", "430", "462", "-6.9%",
        "156", "180", "-13.3%", "1,992,934", "2,471,831", "-19.4%", "58,430",
        "65,605", "-10.9%", "317,855", "322,635", "-1.5%", "-8.0%", "699.29",
        "651.79", "+47.50", "289.64",
    ):
        assert token in llms_full_src, f"llms-full.txt.ts missing {token!r}"
    assert "REPO_META" in llms_full_src


def _normalize_try_line(line: str) -> str:
    line = re.sub(r"fingerprint: [0-9a-f]{12}\.\.\.", "fingerprint: <sha256>...", line)
    line = re.sub(r"pinned check_run=[0-9a-f]{8}", "pinned check_run=<run-id>", line)
    return line


def test_website_try_output_matches_live_cli():
    from cairnmind.cli_cmds.try_demo import run_try_sandbox

    website_data = json.loads((WEBSITE / "src" / "data" / "try-output.json").read_text(encoding="utf-8"))
    assert website_data["sourceModule"] == "src/cairnmind/cli_cmds/try_demo.py"
    assert website_data["command"] == "uvx cairnmind try"
    live_lines: list[str] = []
    result = run_try_sandbox(interactive=False, echo=live_lines.append)
    assert result["completed"] is True

    while live_lines and not live_lines[0].strip():
        live_lines.pop(0)
    while live_lines and not live_lines[-1].strip():
        live_lines.pop()

    expected = [_normalize_try_line(line) for line in website_data["lines"]]
    actual = [_normalize_try_line(line) for line in live_lines]
    assert actual == expected, "website/src/data/try-output.json drifted from live `cairnmind try` output"
