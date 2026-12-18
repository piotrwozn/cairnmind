"""Read-only text view of a portable memory snapshot.

The view needs no store, engine, service or model: it validates the package with
the same loader as ``memory inspect`` and prints what the package contains.
"""
from __future__ import annotations

import re

from cairnmind.memory.memory import _load_snapshot
from cairnmind.memory.sensitivity import record_sensitivity, source_sensitivity
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.store import STATUSES

RECORD_KINDS = ("decision", "constraint", "task", "fact", "question", "preference", "checkpoint")
SHOW_KINDS = (*RECORD_KINDS, "plan", "check_run")
_CHECK_CLAIM = "claimed by snapshot; not verified locally"
_OUTPUT_STREAMS = ("stdout", "stderr")
_TASK_CLAIMS = (("test_passed", "test passed"), ("review_passed", "review passed"),
                ("acceptance_passed", "acceptance passed"))


def _block(value):
    # A snapshot is foreign data. Control and bidirectional-override characters could
    # rewrite the terminal or disguise text, so they are printed as visible escapes.
    text = safe_text(str(value).replace("\r\n", "\n"))
    return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _line(value):
    return " ".join(_block(value).split())


def _indented(value, prefix):
    return [prefix + line for line in _block(value).strip("\n").split("\n")]


def _first_line(value):
    return _line(str(value).strip().split("\n", 1)[0])


def _plural(count, noun):
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _run_passed(run):
    code = run.get("returncode")
    # The same condition as the verifier: a bare "passed" flag is not enough.
    return run.get("passed") is True and run.get("outcome") == "completed" and type(code) is int and code == 0


def _run_result(run):
    if _run_passed(run):
        return "passed"
    code = run.get("returncode")
    return (f"not passed ({_line(run.get('outcome', 'unknown'))}"
            + (f", exit {_line(code)})" if code is not None else ")"))


def _check_run(run):
    return (f"      {_line(run.get('profile_id', '?'))}: {_run_result(run)}, "
            f"ended {_line(run.get('ended_at', 'unknown'))}, "
            f"recorded by {_line(run.get('origin', 'unknown'))}, run {_line(run['id'])}")


def _sort_runs(items):
    ordered = sorted(items, key=lambda r: str(r.get("id") or ""))
    ordered.sort(key=lambda r: str(r.get("ended_at") or ""), reverse=True)
    return ordered


def _code_field(run, field):
    before = run.get("code_before") if isinstance(run.get("code_before"), dict) else {}
    after = run.get("code_after") if isinstance(run.get("code_after"), dict) else {}
    raw_before, raw_after = before.get(field), after.get(field)
    b_val = raw_before if _text_id(raw_before) else None
    a_val = raw_after if _text_id(raw_after) else None
    return (b_val if b_val == a_val else None), b_val, a_val


def _format_code_field(stable, before_val, after_val):
    if before_val == after_val:
        return _line(stable) if stable is not None else "unknown"
    return f"{_line(before_val or 'unknown')} -> {_line(after_val or 'unknown')} (changed during run)"


def _output_source_map(run):
    raw = run.get("source_ids")
    if not isinstance(raw, dict):
        return {}
    return {stream: raw[stream] for stream in _OUTPUT_STREAMS if _text_id(raw.get(stream))}


def _output_sha256(run, sources):
    result = {}
    mapped = _output_source_map(run)
    for stream in _OUTPUT_STREAMS:
        row = sources.get(mapped[stream]) if stream in mapped else None
        raw_sha = _metadata(row).get("raw_sha256") if row else None
        sha = row.get("sha256") if row else None
        result[stream] = raw_sha if _text_id(raw_sha) else (sha if _text_id(sha) else None)
    return result


SOURCE_TEXT_LIMIT = 1200  # characters printed per source
TOTAL_TEXT_LIMIT = 60000  # characters of source text per run


_ESCAPE = re.compile(r"\\(?:x[0-9a-f]{2}|u[0-9a-f]{4})")  # the forms _block writes for what it makes visible


def _text_id(value):
    return isinstance(value, str) and bool(value)


def _metadata(row):
    return row["metadata"] if isinstance(row.get("metadata"), dict) else {}


_EXTERNAL_SOURCE = " (external client's session, never verified)"
_THIRD_PARTY_SOURCE = " (third-party tool result, never verified)"


def _degraded(metadata):
    # The marks the service sets (store.ORIGIN_METADATA); a package can only add them, which makes text less trusted.
    return isinstance(metadata, dict) and metadata.get("origin_evidence") == "degraded"


def _source_mark(row):
    metadata = row.get("metadata") if row else None
    if not isinstance(metadata, dict) or not _degraded(metadata):
        return ""
    return _THIRD_PARTY_SOURCE if str(metadata.get("origin_client", "")).startswith("mcp:") else _EXTERNAL_SOURCE


def _published_line(metadata):
    """The line of a record that came from published memory (#170): who its file says reviewed it, never verified."""
    mark = metadata.get("publication") if isinstance(metadata, dict) else None
    if not isinstance(mark, dict):
        return None
    entries = [entry for entry in mark.get("reviewed_by") or [] if isinstance(entry, dict)]
    if not entries:
        return "  published: imported from published memory; not verified here"
    last = entries[-1]
    return (f"  published: reviewed by {_line(last.get('name') or 'local user')} on "
            f"{_line(last.get('branch') or 'an unknown branch')} at {_line(last.get('commit') or 'an unknown commit')} "
            "(claimed by the file); not verified here")


def _confirmed_line(row, sources, plan_revisions=None):
    """Who the package says confirmed a confirmed record (#177). A package carries no store's own mark:
    the claim is read from the review or form note it carries, and it is a claim wherever it is imported."""
    if row.get("status") != "confirmed" or _published_line(row.get("metadata")):
        return None
    from cairnmind.memory.confirmation import archive_claims
    claims = archive_claims(row, sources, plan_revisions=plan_revisions)
    if not claims:
        return "  confirmed: who confirmed it is not recorded in the package; an import keeps it as confirmed elsewhere"
    last = claims[-1]
    return (f"  confirmed: by {_line(last.get('name') or 'an unnamed person')} on "
            f"{_line(last.get('branch') or 'an unknown branch')} at {_line(last.get('commit') or 'an unknown commit')} "
            "(claimed by the package); an import keeps it as confirmed elsewhere, not verified")


def _origin_line(own, sources):
    """The line saying a record or plan's external/third-party provenance; None otherwise."""
    if _degraded(own):
        client = str(own.get("origin_client", ""))
        if client.startswith("mcp:"):
            return f"  origin: written after a result of the third-party tool server {_line(client[4:])}; never verified"
        return ("  origin: written by an external client's session (history unarchived, evidence degraded); "
                "never verified")
    if sources and all(_source_mark(row) for row in sources):
        # As evidence.evidence_states: such a source never anchors a record, whoever wrote the record.
        return ("  origin: rests only on sources from an external client's session or a third-party tool result; "
                "never verified")
    if isinstance(own, dict) and own.get("origin_history") == "unarchived" and own.get("origin_evidence") == "anchored":
        return "  origin: written by an external client's session (history unarchived, evidence anchored)"
    return None


def _step_mark(own, sources):
    """The never-verified mark of a plan step's task, in the words of its origin line; "" otherwise.

    A step line prints the task's state, and with --kind plan it is the only place the task appears (#158)."""
    if _degraded(own):
        client = str(own.get("origin_client", ""))
        if client.startswith("mcp:"):
            return f" (written after a result of the third-party tool server {_line(client[4:])}; never verified)"
        return " (written by an external client's session; never verified)"
    if sources and all(_source_mark(row) for row in sources):
        return " (rests only on sources from an external client's session or a third-party tool result; never verified)"
    return ""


def _replaced(row):
    """Ids this record replaced: its `supersedes` link and the `superseded_ids` the conflict inbox adds."""
    later = _metadata(row).get("superseded_ids")
    ids = [row.get("supersedes"), *(later if isinstance(later, list) else [])]
    return list(dict.fromkeys(i for i in ids if _text_id(i)))


def _criteria(row):
    """(text, linked check or None) for each acceptance criterion of a task."""
    metadata = _metadata(row)
    criteria, links = metadata.get("acceptance_criteria"), metadata.get("criterion_checks")
    if row.get("kind") != "task" or not isinstance(criteria, list):
        return []
    links = links if isinstance(links, dict) else {}
    return [(text, links.get(text)) for text in criteria if isinstance(text, str)]


def _cut(text, limit):
    """Keep at most `limit` characters, ending at a line boundary when one falls in the second half.

    The text is already escaped, so the cut never ends inside an escape such as \\x1b or \\u202e.
    """
    if len(text) <= limit:
        return text
    for start in range(max(0, limit - 5), limit):
        match = _ESCAPE.match(text, start)
        if match and match.end() > limit:
            limit = start
            break
    head = text[:limit]
    boundary = head.rfind("\n")
    return head[:boundary] if boundary >= limit // 2 else head


def _prepared(identifier, sources, cache):
    """(why the source is not printed or None, its escaped text), worked out once per source and run."""
    if identifier not in cache:
        row = sources.get(identifier)
        text = row.get("content") if row else None
        if row is None:
            cache[identifier] = ("missing from this package", "")
        elif not isinstance(text, str) or "\x00" in text:
            cache[identifier] = ("not text", "")
        elif not text.strip():
            cache[identifier] = ("empty", "")
        else:
            # Bound the text as it will be printed, so that escapes cannot make a line longer than it looks.
            cache[identifier] = (None, _block(text).strip("\n"))
    return cache[identifier]


def _source_lines(ids, sources, left, cache):
    """Lines that print the text of a record's sources.

    Returns the lines, the text they show (the only text --grep may match), the characters used and whether
    the total bound cut or skipped a text. A source is named, not printed, when it is not text or empty;
    a package the loader accepts has neither a missing source nor non-string text.
    """
    lines, seen, used, limited = [], [], 0, False
    for identifier in dict.fromkeys(ids):
        row = sources.get(identifier)
        # Each text names its own class, as the record's block names the highest of them (#180, #241).
        name = (_line(row["uri"]) + _source_mark(row) + f" (sensitivity: {source_sensitivity(row)})"
                if row else _line(identifier))
        why, whole = _prepared(identifier, sources, cache)
        if why:
            lines.append(f"  source {name}: {why}, not shown")
        elif left - used <= 0:
            limited = True
        else:
            allowed = min(SOURCE_TEXT_LIMIT, left - used)
            kept = _cut(whole, allowed)
            if not kept:
                # Not even one whole character fits: the total bound is reached, so later texts get nothing either.
                limited, used = True, left
                continue
            limited = limited or (allowed < SOURCE_TEXT_LIMIT and len(kept) < len(whole))
            lines += [f"  source {name}:", *_indented(kept, "    | ")]
            if len(kept) < len(whole):
                lines.append(f"    ({len(whole) - len(kept)} more characters left out)")
            seen.append(kept)
            used += len(kept)
    return lines, seen, used, limited


def _validate_filters(kind, status):
    if kind is not None and kind not in SHOW_KINDS:
        raise ValueError(f"Unknown kind {kind!r}; choose one of: {', '.join(SHOW_KINDS)}")
    if status is not None and status not in STATUSES:
        raise ValueError(f"Unknown status {status!r}; choose one of: {', '.join(sorted(STATUSES))}")
    if kind == "plan" and status is not None:
        raise ValueError("Plans have no status; use --status with records only")
    if kind == "check_run" and status is not None:
        raise ValueError("Check runs have no status; use --status with records only")


def _check_run_grep_fields(run, output_seen=()):
    values = [run.get("profile_id"), run.get("id"), run.get("task_id"),
              run.get("profile_hash"), run.get("outcome")]
    for field in ("head", "manifest_hash"):
        _, before_val, after_val = _code_field(run, field)
        values.extend((before_val, after_val))
    reasons = run.get("reasons")
    if isinstance(reasons, list):
        values.extend(reasons)
    return [*(_line(value) for value in values if value is not None), *output_seen]


def _check_run_output_lines(run, sources, left, cache, indent):
    ids = list(_output_source_map(run).values())
    if not ids:
        return [], [], 0, False
    raw_lines, seen, used, hit = _source_lines(ids, sources, left, cache)
    if indent:
        raw_lines = [indent + line for line in raw_lines]
    return raw_lines, seen, used, hit


def _check_run_output_data(run, sources, left, cache):
    mapped = _output_source_map(run)
    outputs = {"stdout": None, "stderr": None}
    used, truncated = 0, False
    for stream in _OUTPUT_STREAMS:
        identifier = mapped.get(stream)
        if not identifier:
            continue
        why, whole = _prepared(identifier, sources, cache)
        if why:
            continue
        if left - used <= 0:
            truncated = True
            continue
        allowed = min(SOURCE_TEXT_LIMIT, left - used)
        kept = _cut(whole, allowed)
        if not kept:
            truncated, used = True, left
            continue
        if len(kept) < len(whole):
            truncated = True
        outputs[stream] = kept
        used += len(kept)
    return outputs, used, truncated


def _check_run_detail_lines(run, sources, indent, output_lines=()):
    reasons = run.get("reasons")
    reason_items = [item for item in reasons if item is not None] if isinstance(reasons, list) else []
    out_sha = _output_sha256(run, sources)
    code = run.get("returncode")
    lines = [
        f"{indent}origin: {_line(run.get('origin') or 'unknown')} ({_CHECK_CLAIM})",
        f"{indent}worktree: {_line(run.get('worktree') or 'unknown')}",
        f"{indent}started: {_line(run.get('started_at') or 'unknown')}  "
        f"ended: {_line(run.get('ended_at') or 'unknown')}",
        f"{indent}outcome: {_line(run.get('outcome') or 'unknown')}  "
        f"returncode: {_line(code if code is not None else 'none')}  "
        f"passed: {'true' if _run_passed(run) else 'false'}",
    ]
    if reason_items:
        lines.append(f"{indent}reasons: " + "; ".join(_line(item) for item in reason_items))
    for field in ("head", "manifest_hash"):
        lines.append(f"{indent}{field}: {_format_code_field(*_code_field(run, field))}")
    lines += [
        f"{indent}profile_hash: {_line(run.get('profile_hash') or 'unknown')}",
        f"{indent}task_definition_hash: {_line(run.get('task_definition_hash') or 'unknown')}",
        f"{indent}fingerprint: {_format_code_field(*_code_field(run, 'fingerprint'))}",
        f"{indent}stdout raw_sha256: {_line(out_sha['stdout'] or 'none')}",
        f"{indent}stderr raw_sha256: {_line(out_sha['stderr'] or 'none')}",
        *output_lines,
    ]
    return lines


def _format_standalone_run(run, sources, task_ids, output_lines=()):
    task_id = run.get("task_id")
    if not _text_id(task_id):
        task_label = "unknown (orphan)"
    elif task_id not in task_ids:
        task_label = f"{_line(task_id)} (orphan)"
    else:
        task_label = _line(task_id)
    return [
        "",
        f"[check_run] {_line(run.get('profile_id', '?'))}: {_run_result(run)}, "
        f"ended {_line(run.get('ended_at', 'unknown'))}",
        f"  id: {_line(run.get('id', 'unknown'))}  task: {task_label}",
        *_check_run_detail_lines(run, sources, "  ", output_lines),
    ]


def _serialize_check_run(run, sources, *, outputs=None, outputs_truncated=False):
    reasons = run.get("reasons")
    entry = {
        "id": run.get("id"),
        "task_id": run.get("task_id"),
        "profile_id": run.get("profile_id"),
        "claimed_origin": run.get("origin"),
        "verified_locally": False,
        "head": None,
        "manifest_hash": None,
        "profile_hash": run.get("profile_hash"),
        "task_definition_hash": run.get("task_definition_hash"),
        "fingerprint": None,
        "returncode": run.get("returncode"),
        "outcome": run.get("outcome"),
        "passed": _run_passed(run),
        "reasons": list(reasons) if isinstance(reasons, list) else [],
        "worktree": run.get("worktree"),
        "started_at": run.get("started_at"),
        "ended_at": run.get("ended_at"),
        "output_sha256": _output_sha256(run, sources),
    }
    for field in ("head", "manifest_hash", "fingerprint"):
        stable, before_val, after_val = _code_field(run, field)
        entry[field] = stable
        if before_val != after_val:
            entry[f"{field}_before"] = before_val
            entry[f"{field}_after"] = after_val
    if outputs is not None:
        entry["outputs"] = outputs
        if outputs_truncated:
            entry["outputs_truncated"] = True
    return entry


def _select_base(payload, *, kind, status, grep, sources_text, include_task_run_outputs=False):
    _validate_filters(kind, status)
    needle = grep.casefold() if grep else None
    sources = {row["id"]: row for row in payload["sources"]}
    records = {row["id"]: row for row in payload["records"]}
    task_ids = {row["id"] for row in records.values() if row.get("kind") == "task"}
    runs = {}
    for run in payload["check_runs"]:
        runs.setdefault(run.get("task_id"), []).append(run)

    def uris(source_ids):
        return [sources[i]["uri"] for i in source_ids if i in sources]

    def found(*texts):
        return needle is None or any(needle in str(text).casefold() for text in texts)

    candidates = [row for row in records.values() if kind in (None, row["kind"]) and status in (None, row["status"])]
    order = {name: index for index, name in enumerate(RECORD_KINDS)}
    candidates.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    candidates.sort(key=lambda row: order.get(row["kind"], len(order)))
    # Source texts are laid out in the order they will be printed, so that the total bound falls where the
    # reader sees it and --grep can match only text that is on the screen.
    shown_records, texts, run_texts, left, limited, escaped = [], {}, {}, TOTAL_TEXT_LIMIT, False, {}
    for row in candidates:
        lines, seen, used, hit = (_source_lines(row["source_ids"], sources, left, escaped) if sources_text
                                  else ([], [], 0, False))
        # A text the bound hid can hide a match as well, so the note does not depend on the record being shown.
        limited = limited or hit
        criteria = [_line(part) for pair in _criteria(row) for part in pair if part]  # as printed
        if found(row["content"], row["key"], *uris(row["source_ids"]), *seen, *criteria):
            shown_records.append(row)
            texts[row["id"]] = lines
            left -= used
            if include_task_run_outputs and sources_text and row["kind"] == "task" and runs.get(row["id"]):
                for run in _sort_runs(runs[row["id"]]):
                    r_lines, _, r_used, r_hit = _check_run_output_lines(run, sources, left, escaped, "      ")
                    limited = limited or r_hit
                    run_texts[id(run)] = r_lines
                    left -= r_used
    shown_plans = [] if kind not in (None, "plan") or status is not None else [
        row for row in sorted(payload["plans"], key=lambda row: (row["title"], row["id"]))
        if found(row["title"], row["goal"], *row["constraints"],
                 *(_first_line(records[step]["content"]) for step in row["step_ids"]), *uris(row["source_ids"]))]
    return {
        "sources": sources,
        "records": records,
        "task_ids": task_ids,
        "runs": runs,
        "uris": uris,
        "found": found,
        "shown_records": shown_records,
        "texts": texts,
        "run_texts": run_texts,
        "shown_plans": shown_plans,
        "left": left,
        "limited": limited,
        "escaped": escaped,
    }


def render_snapshot(manifest, payload, *, kind=None, status=None, grep=None, sources_text=False, check_details=False):
    """Return the text view of an already validated snapshot."""
    show_details = bool(check_details) or kind == "check_run"
    state = _select_base(
        payload,
        kind=kind,
        status=status,
        grep=grep,
        sources_text=sources_text,
        include_task_run_outputs=show_details and kind != "check_run",
    )
    sources, records, task_ids = state["sources"], state["records"], state["task_ids"]
    runs, uris, found = state["runs"], state["uris"], state["found"]
    shown_records, texts, shown_plans = state["shown_records"], state["texts"], state["shown_plans"]
    run_texts, left, limited, escaped = state["run_texts"], state["left"], state["limited"], state["escaped"]

    def listed(source_ids):
        return ", ".join(_line(sources[i]["uri"]) + _source_mark(sources[i]) for i in source_ids if i in sources)

    def origin(own, source_ids):
        return _origin_line(own, [sources.get(i) for i in source_ids])

    replacing = {}
    for row in records.values():
        if _text_id(row.get("supersedes")):
            replacing.setdefault(row["supersedes"], row["id"])  # the first of several is named

    def replaced_by(row):
        """The record that replaced this one: the conflict inbox's note first, then the back-link, as conflicts.py."""
        if row["status"] != "superseded":
            return None
        later = _metadata(row).get("superseded_by")
        return later if _text_id(later) else replacing.get(row["id"])

    def named(identifier):
        other = records.get(identifier)
        return _line(identifier) + (f" ({_line(other['key'])})" if other else "")

    all_runs = payload["check_runs"]
    shown_runs, total_standalone_runs, standalone_orphan = [], 0, False
    if kind == "check_run":
        total_standalone_runs = len(all_runs)
        for run in _sort_runs(all_runs):
            r_lines, seen, used, hit = (_check_run_output_lines(run, sources, left, escaped, "")
                                        if sources_text else ([], [], 0, False))
            limited = limited or hit
            if found(*_check_run_grep_fields(run, seen)):
                shown_runs.append(run)
                run_texts[id(run)] = r_lines
                left -= used
    elif show_details and kind is None and status is None:
        orphans = [run for run in all_runs if not (_text_id(run.get("task_id")) and run["task_id"] in task_ids)]
        if orphans:
            standalone_orphan = True
            total_standalone_runs = len(orphans)
            for run in _sort_runs(orphans):
                r_lines, seen, used, hit = (_check_run_output_lines(run, sources, left, escaped, "")
                                            if sources_text else ([], [], 0, False))
                limited = limited or hit
                if found(*_check_run_grep_fields(run, seen)):
                    shown_runs.append(run)
                    run_texts[id(run)] = r_lines
                    left -= used

    project, counts = manifest["project"], manifest["counts"]
    out = ["Portable memory snapshot (read-only view; nothing is imported or written)",
           f"project:   {_line(project['name'])} ({_line(project['id'])})",
           f"snapshot:  {_line(manifest['snapshot_id'])}",
           f"created:   {_line(manifest.get('created_at') or 'unknown')}",
           f"origin:    {_line(manifest['origin_root'])}",
           "contains:  " + ", ".join((_plural(counts["records"], "record"), _plural(counts["plans"], "plan"),
                                       _plural(counts["sources"], "source"),
                                       _plural(counts["check_runs"], "historical check run")))]
    completeness = manifest.get("completeness")
    waiting = completeness.get("pending_analysis") if isinstance(completeness, dict) else None
    if type(waiting) is int and waiting > 0:
        out.append(f"note:      {_plural(waiting, 'source')} still waited for analysis when the snapshot was taken")
    filters = [f"{name}={_line(value)}" for name, value in (("kind", kind), ("status", status), ("grep", grep)) if value]
    if filters:
        out.append("filters:   " + " ".join(filters))

    if kind not in ("plan", "check_run"):
        out += ["", f"Records ({len(shown_records)} shown of {len(records)})"]
    plan_revisions = {r["id"]: r for r in payload.get("plan_revisions") or [] if isinstance(r, dict) and r.get("id")}
    for row in shown_records:
        metadata = row["metadata"]
        out += ["", f"[{row['kind']}] {row['status']}, version {row['version']}, "
                    f"updated {_line(row.get('updated_at') or 'unknown')}",
                f"  id: {_line(row['id'])}" + ("" if row["key"] == row["id"] else f"  key: {_line(row['key'])}"),
                *_indented(row["content"], "  | ")]
        if origin_line := origin(metadata, row["source_ids"]):
            out.append(origin_line)
        if published_line := _published_line(metadata):
            out.append(published_line)
        if confirmed_line := _confirmed_line(row, sources, plan_revisions=plan_revisions):
            out.append(confirmed_line)
        out.append(f"  sensitivity: {record_sensitivity(row, sources)}")
        if _replaced(row):
            out.append("  replaces: " + ", ".join(named(i) for i in _replaced(row)))
        later = replaced_by(row)
        if later:
            out.append(f"  replaced by: {named(later)}")
        out += ["  sources: " + listed(row["source_ids"]), *texts[row["id"]]]
        if row["kind"] != "task":
            continue
        out.append(f"  state: {_line(metadata.get('state', 'todo'))}")
        if _criteria(row):
            out.append("  acceptance criteria:")
            out += [f"    - {_line(text)} ({'check: ' + _line(check) if check else 'no check'})"
                    for text, check in _criteria(row)]
        if metadata.get("depends_on"):
            out.append("  depends on: " + ", ".join(_line(i) for i in metadata["depends_on"]))
        claims = [label for flag, label in _TASK_CLAIMS if metadata.get(flag) is True]
        if claims:
            out.append("  reported by an agent, not verified by this view: " + ", ".join(claims))
        if runs.get(row["id"]):
            out.append("  historical check runs (carried in this snapshot; not fresh evidence for your checkout):")
            if show_details:
                for run in _sort_runs(runs[row["id"]]):
                    out.append(_check_run(run))
                    out += _check_run_detail_lines(run, sources, "        ", run_texts.get(id(run), ()))
            else:
                out += [_check_run(run) for run in sorted(runs[row["id"]], key=lambda r: str(r.get("ended_at") or ""),
                                                          reverse=True)]

    if kind == "check_run":
        out += ["", f"Historical check runs ({len(shown_runs)} shown of {total_standalone_runs}) — {_CHECK_CLAIM}"]
        for run in shown_runs:
            out += _format_standalone_run(run, sources, task_ids, run_texts.get(id(run), ()))

    if limited:
        out += ["", f"Source texts are limited to {TOTAL_TEXT_LIMIT:,} characters in all; further texts are not shown."]

    if kind in (None, "plan") and status is None:
        out += ["", f"Plans ({len(shown_plans)} shown of {len(payload['plans'])})"]
    for row in shown_plans:
        active = ", active in the origin worktree" if row["id"] == manifest.get("active_plan_id") else ""
        out += ["", f"[plan] {_line(row['title'])}, version {row['version']}{active}", f"  id: {_line(row['id'])}"]
        if plan_origin := origin(row, row["source_ids"]):
            out.append(plan_origin)
        out.append(f"  sensitivity: {record_sensitivity(row, sources)}")
        if row["goal"].strip():
            out += ["  goal:", *_indented(row["goal"], "  | ")]
        out += [f"  constraint: {_line(item)}" for item in row["constraints"]]
        if uris(row["source_ids"]):
            out.append("  sources: " + listed(row["source_ids"]))
        for number, step in enumerate(row["step_ids"], 1):
            task = records[step]
            out.append(f"  {number}. [{_line(task['metadata'].get('state', 'todo'))}] "
                       f"{_first_line(task['content'])} ({_line(step)})"
                       + _step_mark(task["metadata"], [sources.get(i) for i in task["source_ids"]]))
    if standalone_orphan and (shown_runs or not grep):
        out += [
            "",
            f"Historical check runs (orphan, {len(shown_runs)} shown of {total_standalone_runs}) — {_CHECK_CLAIM}",
        ]
        for run in shown_runs:
            out += _format_standalone_run(run, sources, task_ids, run_texts.get(id(run), ()))
    if not shown_records and not shown_plans and not shown_runs:
        if filters:
            out += ["", "Nothing in this snapshot matches the filters."]
        elif payload["sources"]:
            out += ["", f"This snapshot has no records or plans yet ({_plural(len(payload['sources']), 'source')})."]
        else:
            out += ["", "This snapshot is empty."]
    return "\n".join(out)


def _snapshot_payload_data(manifest, payload, *, kind=None, status=None, grep=None, sources_text=False,
                           check_details=False):
    state = _select_base(payload, kind=kind, status=status, grep=grep, sources_text=sources_text)
    sources, runs, found = state["sources"], state["runs"], state["found"]
    shown_records, shown_plans = state["shown_records"], state["shown_plans"]
    left, escaped = state["left"], state["escaped"]
    all_runs = payload["check_runs"]
    attached_ids = {id(run) for row in shown_records if row["kind"] == "task" for run in runs.get(row["id"], ())}
    if kind == "check_run":
        pool = _sort_runs(all_runs)
    elif kind == "task" or (kind is None and status is not None):
        pool = _sort_runs([run for run in all_runs if id(run) in attached_ids])
    elif kind is None:
        pool = _sort_runs(all_runs)
    else:
        pool = []

    serialized = []
    for run in pool:
        outputs, used, truncated = (_check_run_output_data(run, sources, left, escaped)
                                    if sources_text else (None, 0, False))
        include = True
        if grep and (kind == "check_run" or (kind is None and status is None and id(run) not in attached_ids)):
            seen = [text for text in (outputs or {}).values() if text]
            include = found(*_check_run_grep_fields(run, seen))
        if not include:
            continue
        left -= used
        serialized.append(_serialize_check_run(run, sources, outputs=outputs, outputs_truncated=truncated))

    return {
        "snapshot_id": manifest["snapshot_id"],
        "project": dict(manifest["project"]),
        "origin_root": manifest["origin_root"],
        "created_at": manifest.get("created_at"),
        "verified_locally": False,
        "filters": {
            "kind": kind,
            "status": status,
            "grep": grep,
            "checks": bool(check_details),
            "sources": bool(sources_text),
        },
        "records": [dict(row) for row in shown_records],
        "plans": [dict(row) for row in shown_plans],
        "check_runs": serialized,
    }


def _load_authorized(path, expected_snapshot_id=None):
    _, _, manifest, payload = _load_snapshot(path)
    if expected_snapshot_id is not None and manifest["snapshot_id"] != expected_snapshot_id:
        raise ValueError("Memory package changed while it was being authorized")
    return manifest, payload


def show_snapshot(path, *, kind=None, status=None, grep=None, sources_text=False, check_details=False,
                  expected_snapshot_id=None):
    """Validate the package exactly as ``inspect_snapshot`` does, then render it."""
    manifest, payload = _load_authorized(path, expected_snapshot_id)
    return render_snapshot(manifest, payload, kind=kind, status=status, grep=grep, sources_text=sources_text,
                           check_details=check_details)


def snapshot_data(path, *, kind=None, status=None, grep=None, sources_text=False, check_details=False,
                  expected_snapshot_id=None):
    """Validate the package exactly as ``inspect_snapshot`` does, then return structured data."""
    manifest, payload = _load_authorized(path, expected_snapshot_id)
    return _snapshot_payload_data(manifest, payload, kind=kind, status=status, grep=grep, sources_text=sources_text,
                                  check_details=check_details)
