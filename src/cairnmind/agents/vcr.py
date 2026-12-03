"""Deterministic VCR record/replay cassette layer for model inference evaluations.

Records and replays `chat`, `embed`, `models`, `model_identity`, and `model_digest` calls
so PR CI can run real evaluation pipelines (`eval extraction`, `eval run`, `eval memory`)
deterministically in seconds with zero GPU/Ollama dependency and zero `not_run` (exit 3) skips.

Under `--replay`, any request missing from the cassette raises `CassetteMissError` immediately
(fail-closed, never falls back to network, CLI exits 1).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

CASSETTE_FORMAT = "cairnmind-vcr-cassette"
CASSETTE_VERSION = 1

_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")
_POSIX_SEG = r"[^\s/:\"'`<>()\[\]{}](?:[^/:\"'`<>()\[\]{}\r\n\t]*[^\s/:\"'`<>()\[\]{}])?"
_TEMP_PATH = re.compile(
    rf"(?:(?<=^)|(?<=[\s\"'`=(]))(?:[A-Za-z]:)?(?:/{_POSIX_SEG})*/cairnmind-(?:eval|memory-eval|repo-eval)-[A-Za-z0-9_-]+"
)
_WIN_SEG = r"[^\s\\/:*?\"<>|](?:[^\\/:*?\"<>|\r\n\t]*[^\s\\/:*?\"<>|])?"
_WIN_SEP = r"\\{1,4}"
_WIN_TEMP_PATH = re.compile(
    rf"(?:(?<=^)|(?<=[\s\"'`=(]))(?:\\{{2,8}}\?{_WIN_SEP})?[A-Za-z]:{_WIN_SEP}(?:{_WIN_SEG}{_WIN_SEP})*cairnmind-(?:eval|memory-eval|repo-eval)-[A-Za-z0-9_-]+"
)
_DEF_ID = re.compile(r"\bdefinition:[0-9a-f]{64}\b")
_DEF_ID_CAPTURE = re.compile(r"\bdefinition:([0-9a-f]{64})\b")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_EVAL_TMP_MARKER = "<EVAL_TMP>"


def _norm_scalar_str(text: str) -> str:
    """Normalize transient paths, timestamps, and definition IDs inside scalar strings."""
    out = _TEMP_PATH.sub(_EVAL_TMP_MARKER, text)
    out = _WIN_TEMP_PATH.sub(_EVAL_TMP_MARKER, out)
    out = _ISO_TS.sub("<TIMESTAMP>", out)
    return _DEF_ID.sub("definition:<NODE_ID>", out)


def _is_graph_payload(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("nodes"), list)
        and isinstance(obj.get("edges"), list)
        and "node_budget" in obj
        and "max_depth" in obj
    )


def eval_norm_text(text: str) -> str:
    """Normalize ephemeral eval root paths to `<EVAL_TMP>` with O(1) fast path for non-eval strings."""
    if "cairnmind-" not in text:
        return text
    out = _TEMP_PATH.sub(_EVAL_TMP_MARKER, text)
    return _WIN_TEMP_PATH.sub(_EVAL_TMP_MARKER, out)


def _eval_temp_spans(text: str) -> list[tuple[int, int]]:
    if "cairnmind-" not in text:
        return []
    raw_spans = [
        (m.start(), m.end())
        for pattern in (_TEMP_PATH, _WIN_TEMP_PATH)
        for m in pattern.finditer(text)
    ]
    if not raw_spans:
        return []
    raw_spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    merged: list[tuple[int, int]] = []
    cur_end = 0
    for start, end in raw_spans:
        if start < cur_end:
            continue
        merged.append((start, end))
        cur_end = end
    return merged


def eval_slice(text: str, limit: int) -> tuple[str, bool]:
    """Slice `text` by normalized eval-path width (`<EVAL_TMP>` = 10) without clipping temp-path tokens."""
    if limit <= 0:
        return "", bool(text)
    spans = _eval_temp_spans(text)
    if not spans:
        return text[:limit], len(text) > limit
    norm_w = 0
    pos = 0
    marker_len = len(_EVAL_TMP_MARKER)
    for start, end in spans:
        plain_len = start - pos
        if norm_w + plain_len > limit:
            cut = pos + (limit - norm_w)
            return text[:cut], True
        norm_w += plain_len
        if norm_w + marker_len > limit:
            return text[:start], True
        norm_w += marker_len
        pos = end
    tail_len = len(text) - pos
    if norm_w + tail_len > limit:
        cut = pos + (limit - norm_w)
        return text[:cut], True
    return text, False


def eval_json_len(value: Any) -> int:
    """Measure JSON-serialized character length with ephemeral eval roots normalized to `<EVAL_TMP>`."""
    raw = json.dumps(value, ensure_ascii=False)
    return len(eval_norm_text(raw))


class CassetteMissError(RuntimeError):
    """A replayed request did not match any recorded entry in the VCR cassette."""


class DeterministicIdGenerator:
    """Produces repeatable UUIDv4-shaped IDs and markers during VCR record/replay eval runs."""

    def __init__(self, seed: str = "cairnmind-vcr-seed-v1"):
        self._seed = seed
        self._counter = 0
        self._ts_counter = 0

    def next_uuid(self) -> str:
        self._counter += 1
        digest = hashlib.sha256(f"{self._seed}:uuid:{self._counter}".encode()).digest()
        raw = bytearray(digest[:16])
        raw[6] = (raw[6] & 0x0F) | 0x40
        raw[8] = (raw[8] & 0x3F) | 0x80
        return str(UUID(bytes=bytes(raw)))

    def next_hex(self, length: int = 12) -> str:
        self._counter += 1
        digest = hashlib.sha256(f"{self._seed}:hex:{self._counter}".encode()).hexdigest()
        return digest[:length]

    def next_timestamp(self) -> str:
        self._ts_counter += 1
        dt = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(microseconds=self._ts_counter)
        return dt.isoformat(timespec="microseconds")


@contextmanager
def deterministic_uuid4(seed: str = "cairnmind-vcr-seed-v1"):
    """Temporarily replace `uuid4` and `sql.utc_now` across Cairnmind modules for repeatable VCR evals."""
    import importlib
    import sys
    import uuid as _uuid
    from contextlib import suppress

    for preload_name in (
        "cairnmind.storage.sql",
        "cairnmind.store",
        "cairnmind.storage.store_records",
        "cairnmind.storage.journal",
        "cairnmind.storage.sqlite_backend",
        "cairnmind.storage.store_writer",
        "cairnmind.memory.plans",
        "cairnmind.memory.memory",
        "cairnmind.memory.confirmation",
        "cairnmind.memory.sessions",
        "cairnmind.agents.agent",
        "cairnmind.agents.retrieval",
        "cairnmind.agents.evaluation",
        "cairnmind.agents.memory_evaluation",
        "cairnmind.agents.repository_evaluation",
    ):
        with suppress(ImportError):
            importlib.import_module(preload_name)

    sql_mod: Any = importlib.import_module("cairnmind.storage.sql")
    orig_uuid4 = _uuid.uuid4
    orig_utc_now = sql_mod.utc_now
    gen = DeterministicIdGenerator(seed)

    def fake_uuid4() -> UUID:
        return UUID(gen.next_uuid())

    def fake_utc_now() -> str:
        return gen.next_timestamp()

    patched: list[tuple[Any, str, Any]] = [
        (_uuid, "uuid4", orig_uuid4),
        (sql_mod, "utc_now", orig_utc_now),
    ]
    _uuid.uuid4 = fake_uuid4
    sql_mod.utc_now = fake_utc_now
    for mod_name, mod in sorted(list(sys.modules.items())):
        if mod is None or (mod_name != "cairnmind" and not mod_name.startswith("cairnmind.")):
            continue
        mod_any: Any = mod
        current = getattr(mod_any, "uuid4", None)
        if callable(current) and current is not fake_uuid4:
            patched.append((mod_any, "uuid4", current))
            mod_any.uuid4 = fake_uuid4
        current_utc = getattr(mod_any, "utc_now", None)
        if current_utc is orig_utc_now and current_utc is not fake_utc_now:
            patched.append((mod_any, "utc_now", current_utc))
            mod_any.utc_now = fake_utc_now
    try:
        yield gen
    finally:
        for obj, attr, original in reversed(patched):
            setattr(obj, attr, original)
        # Also restore any Cairnmind modules lazily imported while fake_uuid4 / fake_utc_now were active.
        for mod_name, mod in list(sys.modules.items()):
            if mod is None or (mod_name != "cairnmind" and not mod_name.startswith("cairnmind.")):
                continue
            mod_any = mod
            if getattr(mod_any, "uuid4", None) is fake_uuid4:
                mod_any.uuid4 = orig_uuid4
            if getattr(mod_any, "utc_now", None) is fake_utc_now:
                mod_any.utc_now = orig_utc_now


def _ordered_graph_elements(
    out: dict[str, Any], *, norm_text: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Return deterministically sorted nodes, edges, and raw-hex-to-placeholder map."""
    nodes = out.get("nodes")
    edges = out.get("edges")
    if not (isinstance(nodes, list) and isinstance(edges, list)):
        return [], [], {}
    dict_nodes: list[dict[str, Any]] = [n for n in nodes if isinstance(n, dict)]
    if len(dict_nodes) != len(nodes):
        return [], [], {}

    def _s(value: Any) -> str:
        text = str(value or "")
        return _norm_scalar_str(text) if norm_text else text

    raw_by_id: dict[str, tuple[str, str, str]] = {}
    for node in dict_nodes:
        nid = str(node.get("id") or "")
        if nid:
            raw_by_id[nid] = (_s(node.get("kind")), _s(node.get("label")), _s(node.get("source_id")))

    neighbor_sigs: dict[str, list[str]] = {}
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        ekind = _s(edge.get("kind"))
        estatus = _s(edge.get("status"))
        esrc = _s(edge.get("source_id"))
        fid = str(edge.get("from_id") or "")
        tid = str(edge.get("to_id") or "")
        if fid:
            peer_to = raw_by_id.get(tid, ("", "", "<EXT>" if _HEX64.match(tid) else _s(tid)))
            neighbor_sigs.setdefault(fid, []).append(
                f"out:{ekind}:{estatus}:{esrc}:{peer_to[0]}:{peer_to[1]}:{peer_to[2]}"
            )
        if tid:
            peer_from = raw_by_id.get(fid, ("", "", "<EXT>" if _HEX64.match(fid) else _s(fid)))
            neighbor_sigs.setdefault(tid, []).append(
                f"in:{ekind}:{estatus}:{esrc}:{peer_from[0]}:{peer_from[1]}:{peer_from[2]}"
            )

    def _node_sort_key(node: dict[str, Any]) -> tuple[Any, ...]:
        raw_meta = node.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        nid = str(node.get("id") or "")
        return (
            int(node.get("distance") or 0),
            _s(node.get("kind")),
            _s(node.get("label")),
            _s(node.get("source_id")),
            bool(node.get("provenance_outside_worktree")),
            _s(meta.get("status")),
            _s(meta.get("source_kind")),
            _s(meta.get("record_id")),
            _s(meta.get("reason")),
            bool(meta.get("unresolved")),
            int(meta.get("line_start") or meta.get("line") or 0),
            int(meta.get("line_end") or 0),
            tuple(sorted(neighbor_sigs.get(nid, []))),
            nid if not _HEX64.match(nid) else "",
        )

    dict_nodes.sort(key=_node_sort_key)
    node_id_map: dict[str, str] = {}
    for idx, node in enumerate(dict_nodes, start=1):
        nid = str(node.get("id") or "")
        if _HEX64.match(nid):
            node_id_map[nid] = f"<GRAPH_NODE_{idx}>"

    dict_edges: list[dict[str, Any]] = [e for e in edges if isinstance(e, dict)]

    def _mapped_peer(val: str) -> str:
        if _HEX64.match(val):
            return node_id_map.get(val, "<GRAPH_EXT_NODE>")
        return _s(val)

    dict_edges.sort(
        key=lambda e: (
            _s(e.get("kind")),
            _mapped_peer(str(e.get("from_id") or "")),
            _mapped_peer(str(e.get("to_id") or "")),
            _s(e.get("source_id")),
            _s(e.get("status")),
            bool(e.get("provenance_outside_worktree")),
        )
    )
    return dict_nodes, dict_edges, node_id_map


def _normalize_graph_payload(out: dict[str, Any]) -> None:
    """Replace temp-path-hashed 64-hex graph node/edge IDs deterministically inside graph tool outputs."""
    nodes = out.get("nodes")
    edges = out.get("edges")
    if not (isinstance(nodes, list) and isinstance(edges, list)):
        return
    dict_nodes, normalized_edges, node_id_map = _ordered_graph_elements(out, norm_text=False)
    if len(dict_nodes) != len(nodes):
        return

    for node in dict_nodes:
        raw_meta = node.get("metadata")
        if isinstance(raw_meta, dict):
            # public_metadata() varies path truncation / omitted_fields / truncated flags with TMPDIR length.
            raw_meta.pop("path", None)
            raw_meta.pop("root", None)
            raw_meta.pop("worktree", None)
            raw_meta.pop("truncated", None)
            raw_meta.pop("omitted_fields", None)
        nid = str(node.get("id") or "")
        if nid in node_id_map:
            node["id"] = node_id_map[nid]

    for idx, edge in enumerate(normalized_edges, start=1):
        for field in ("from_id", "to_id"):
            val = str(edge.get(field) or "")
            if _HEX64.match(val):
                edge[field] = node_id_map.get(val, "<GRAPH_EXT_NODE>")
        eid = str(edge.get("id") or "")
        if _HEX64.match(eid):
            edge["id"] = f"<GRAPH_EDGE_{idx}>"

    out["nodes"] = dict_nodes
    if len(normalized_edges) == len(edges):
        out["edges"] = normalized_edges

    raw_sources = out.get("sources")
    if isinstance(raw_sources, list):
        dict_sources: list[dict[str, Any]] = [s for s in raw_sources if isinstance(s, dict)]
        if len(dict_sources) == len(raw_sources):
            dict_sources.sort(
                key=lambda s: (
                    str(s.get("uri") or ""),
                    str(s.get("id") or ""),
                    str(s.get("sha256") or ""),
                    bool(s.get("historical")),
                )
            )
            out["sources"] = dict_sources


def _new_id_binding_state() -> dict[str, Any]:
    return {
        "raw_to_ph": {},
        "ph_to_raw": {},
        "bare_raw_to_ph": {},
        "def_idx": 0,
        "gnode_idx": 0,
        "gedge_idx": 0,
    }


def _extract_context_id_bindings(
    messages: list[dict[str, Any]],
    *,
    state: dict[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Derive reversible ephemeral ID bindings for `definition:<64-hex>` and graph IDs seen in messages."""
    active = _new_id_binding_state() if state is None else state
    raw_to_ph: dict[str, str] = active["raw_to_ph"]
    ph_to_raw: dict[str, str] = active["ph_to_raw"]
    bare_raw_to_ph: dict[str, str] = active["bare_raw_to_ph"]

    def _bind_def(hex_id: str) -> None:
        def_key = f"definition:{hex_id}"
        if def_key not in raw_to_ph:
            active["def_idx"] += 1
            def_idx = active["def_idx"]
            def_ph = f"definition:<VCR_DEF_{def_idx}>"
            raw_to_ph[def_key] = def_ph
            ph_to_raw[def_ph] = def_key
            if hex_id not in bare_raw_to_ph:
                hex_ph = f"<VCR_DEF_HEX_{def_idx}>"
                bare_raw_to_ph[hex_id] = hex_ph
                raw_to_ph[hex_id] = hex_ph
                ph_to_raw[hex_ph] = hex_id

    def _bind_graph_ids(obj: dict[str, Any]) -> None:
        dict_nodes, dict_edges, _ = _ordered_graph_elements(obj, norm_text=True)
        for node in dict_nodes:
            nid = str(node.get("id") or "")
            if not _HEX64.match(nid) or nid in bare_raw_to_ph:
                continue
            active["gnode_idx"] += 1
            ph = f"<VCR_GNODE_{active['gnode_idx']}>"
            bare_raw_to_ph[nid] = ph
            raw_to_ph[nid] = ph
            ph_to_raw[ph] = nid
            def_key = f"definition:{nid}"
            if def_key not in raw_to_ph:
                def_ph = f"definition:{ph}"
                raw_to_ph[def_key] = def_ph
                ph_to_raw[def_ph] = def_key
        for edge in dict_edges:
            eid = str(edge.get("id") or "")
            if not _HEX64.match(eid) or eid in bare_raw_to_ph:
                continue
            active["gedge_idx"] += 1
            ph = f"<VCR_GEDGE_{active['gedge_idx']}>"
            bare_raw_to_ph[eid] = ph
            raw_to_ph[eid] = ph
            ph_to_raw[ph] = eid

    def _walk(val: Any) -> None:
        if isinstance(val, str):
            stripped = val.strip()
            if len(stripped) >= 2 and stripped[0] in "{[" and stripped[-1] in "}]":
                try:
                    parsed = json.loads(val)
                except (ValueError, TypeError, RecursionError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    _walk(parsed)
                    return
            for match in _DEF_ID_CAPTURE.finditer(val):
                _bind_def(match.group(1))
        elif isinstance(val, list):
            for item in val:
                _walk(item)
        elif isinstance(val, dict):
            if _is_graph_payload(val):
                _bind_graph_ids(val)
            for _, subval in sorted(val.items()):
                _walk(subval)

    _walk(messages)
    return raw_to_ph, ph_to_raw, bare_raw_to_ph


def _substitute_id_tokens(value: Any, mapping: dict[str, str]) -> Any:
    """Substitute mapped ID tokens cleanly across dicts, lists, and strings without altering JSON shape."""
    if not mapping:
        return value
    parts: list[str] = []
    for key in sorted(mapping, key=lambda item: (-len(item), item)):
        if _HEX64.match(key):
            parts.append(rf"(?<![0-9a-fA-F]){re.escape(key)}(?![0-9a-fA-F])")
        elif key.startswith("definition:") and _HEX64.match(key[len("definition:"):]):
            parts.append(rf"\b{re.escape(key)}(?![0-9a-fA-F])")
        else:
            parts.append(re.escape(key))
    pattern = re.compile("|".join(parts))

    def _replace(obj: Any) -> Any:
        if isinstance(obj, str):
            return pattern.sub(lambda m: mapping[m.group(0)], obj)
        if isinstance(obj, list):
            return [_replace(item) for item in obj]
        if isinstance(obj, dict):
            return {k: _replace(v) for k, v in obj.items()}
        return obj

    return _replace(value)


def normalize_for_key(value: Any) -> Any:
    """Normalize transient fields (temp paths, timestamps, JSON strings) before hashing a VCR key."""
    if isinstance(value, str):
        # If string is a JSON object/array, normalize recursively so embedded paths/timestamps normalize too
        stripped = value.strip()
        if len(stripped) >= 2 and stripped[0] in "{[" and stripped[-1] in "}]":
            try:
                parsed = json.loads(value)
            except (ValueError, TypeError, RecursionError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return json.dumps(normalize_for_key(parsed), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return _norm_scalar_str(value)
    if isinstance(value, list):
        return [normalize_for_key(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        raw_truncated = value.get("state_truncated") is True
        for k, v in sorted(value.items()):
            key_str = str(k)
            norm_v = normalize_for_key(v)
            if (
                key_str == "project_state_excerpt"
                and raw_truncated
                and isinstance(v, str)
                and isinstance(norm_v, str)
                and "<EVAL_TMP>" in norm_v
                and (_TEMP_PATH.search(v) is not None or _WIN_TEMP_PATH.search(v) is not None)
            ):
                budget = max(0, len(v) - 360)
                w = 0
                i = 0
                best = 0
                n = len(norm_v)
                while i < n:
                    if norm_v.startswith("<EVAL_TMP>", i):
                        step_w, step_i = 360, len("<EVAL_TMP>")
                    elif norm_v.startswith("<TIMESTAMP>", i):
                        step_w, step_i = 36, len("<TIMESTAMP>")
                    else:
                        step_w, step_i = 1, 1
                    if w + step_w > budget:
                        break
                    w += step_w
                    i += step_i
                    best = i
                if best < n:
                    norm_v = norm_v[:best]
            out[key_str] = norm_v
        if _is_graph_payload(out):
            _normalize_graph_payload(out)
        return out
    return value


def request_key(
    op: str,
    payload: dict[str, Any],
    *,
    extra_bare_map: dict[str, str] | None = None,
) -> str:
    normalized = normalize_for_key({"op": op, "payload": payload})
    bare_map = extra_bare_map
    if bare_map is None and op == "chat" and isinstance(payload, dict) and isinstance(payload.get("messages"), list):
        _, _, bare_map = _extract_context_id_bindings(payload["messages"])
    if bare_map:
        normalized = _substitute_id_tokens(normalized, bare_map)
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class VcrOllama:
    """Record or deterministically replay Ollama `chat`, `embed`, `models`, `model_identity` and `model_digest`."""

    def __init__(
        self,
        cassette_path: str | Path,
        *,
        mode: str,
        inner=None,
        suite: str = "eval",
        chat_model: str | None = None,
        embedding_model: str | None = None,
    ):
        if mode not in {"record", "replay"}:
            raise ValueError(f"Unsupported VCR mode {mode!r}; expected 'record' or 'replay'.")
        if mode == "record" and inner is None:
            raise ValueError("VCR record mode requires a live inner model client.")
        self.cassette_path = Path(cassette_path).expanduser().resolve()
        self.mode = mode
        self.inner = inner
        self.suite = suite
        self.chat_model = chat_model or (getattr(getattr(inner, "settings", None), "chat_model", None) or "cassette-chat")
        self.embedding_model = embedding_model or (
            getattr(getattr(inner, "settings", None), "embedding_model", None) or "cassette-embed"
        )
        self.model_identities: dict[str, str] = {}
        self.model_digests: dict[str, str | None] = {}
        self.models_payload: dict[str, Any] | None = None
        self.entries: dict[str, dict[str, Any]] = {}
        self._seen_counts: dict[str, int] = {}
        self._id_state: dict[str, Any] = _new_id_binding_state()
        self.replay_hits = 0
        self.recorded_count = 0
        if mode == "replay":
            self._load()

    @classmethod
    def record(cls, inner, cassette_path: str | Path, *, suite: str = "eval") -> VcrOllama:
        return cls(cassette_path, mode="record", inner=inner, suite=suite)

    @classmethod
    def replay(cls, cassette_path: str | Path) -> VcrOllama:
        return cls(cassette_path, mode="replay", inner=None)

    def _load(self) -> None:
        if not self.cassette_path.is_file():
            raise ValueError(f"VCR cassette does not exist: {self.cassette_path}")
        try:
            data = json.loads(self.cassette_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read VCR cassette {self.cassette_path}: {exc}") from None
        if (not isinstance(data, dict) or data.get("format") != CASSETTE_FORMAT
                or data.get("format_version") != CASSETTE_VERSION or not isinstance(data.get("entries"), dict)):
            raise ValueError(f"Invalid VCR cassette format in {self.cassette_path}")
        self.suite = str(data.get("suite", "eval"))
        self.model_identities = dict(data.get("model_identities") or {})
        self.model_digests = dict(data.get("model_digests") or {})
        self.models_payload = data.get("models")
        self.entries = dict(data["entries"])

    def save(self) -> Path:
        """Atomically write the recorded cassette to disk with deterministic sorted JSON."""
        self.cassette_path.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "format": CASSETTE_FORMAT,
            "format_version": CASSETTE_VERSION,
            "suite": self.suite,
            "model_identities": dict(sorted(self.model_identities.items())),
            "model_digests": dict(sorted(self.model_digests.items())),
            **({"models": self.models_payload} if self.models_payload is not None else {}),
            "entries": dict(sorted(self.entries.items())),
        }
        encoded = (json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".cairnmind-vcr-", dir=self.cassette_path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.cassette_path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return self.cassette_path

    def _lookup_key(self, base_key: str) -> str:
        count = self._seen_counts.get(base_key, 0)
        self._seen_counts[base_key] = count + 1
        indexed = f"{base_key}#{count}"
        if self.mode == "replay":
            if indexed in self.entries:
                return indexed
            if base_key in self.entries:
                return base_key
            return indexed
        return base_key if count == 0 else indexed

    async def open(self) -> None:
        if self.inner is not None and hasattr(self.inner, "open"):
            await self.inner.open()

    async def aclose(self) -> None:
        if self.inner is not None and hasattr(self.inner, "aclose"):
            await self.inner.aclose()

    def _require_inner(self) -> Any:
        if self.inner is None:
            raise ValueError("VCR record mode requires a live inner model client.")
        return self.inner

    async def models(self) -> dict[str, Any]:
        if self.mode == "replay":
            if self.models_payload is not None:
                return deepcopy(self.models_payload)
            return {
                "models": [
                    {"name": name, "digest": digest or "sha256:" + "0" * 64}
                    for name, digest in sorted(self.model_digests.items())
                ]
            }
        data = await self._require_inner().models()
        self.models_payload = deepcopy(data)
        return data

    async def model_identity(self, name: str) -> str:
        if self.mode == "replay":
            if name in self.model_identities:
                return self.model_identities[name]
            digest = self.model_digests.get(name)
            if digest:
                return f"{name}@{digest}"
            # Match by role fallback when test switches chat_model setting name
            if self.model_identities and len(self.model_identities) == 1:
                return next(iter(self.model_identities.values()))
            raise CassetteMissError(f"VCR cassette {self.cassette_path.name} has no model_identity for {name!r}.")
        identity = await self._require_inner().model_identity(name)
        self.model_identities[name] = identity
        if "@" in identity:
            self.model_digests.setdefault(name, identity.split("@", 1)[1])
        return identity

    async def model_digest(self, name: str) -> str | None:
        if self.mode == "replay":
            if name in self.model_digests:
                return self.model_digests[name]
            ident = self.model_identities.get(name)
            if isinstance(ident, str) and "@" in ident:
                return ident.split("@", 1)[1]
            return None
        inner = self._require_inner()
        digest = await inner.model_digest(name) if hasattr(inner, "model_digest") else None
        self.model_digests[name] = digest
        return digest

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, **kwargs: Any) -> dict:
        key_payload = {
            "messages": messages,
            **({"tools": tools} if tools else {}),
            **({"format": kwargs["format"]} if "format" in kwargs and kwargs["format"] is not None else {}),
            **({"options": kwargs["options"]} if kwargs.get("options") else {}),
        }
        raw_to_ph, ph_to_raw, bare_raw_to_ph = _extract_context_id_bindings(messages, state=self._id_state)
        base_key = request_key("chat", key_payload, extra_bare_map=bare_raw_to_ph or None)
        slot = self._lookup_key(base_key)
        if self.mode == "replay":
            entry = self.entries.get(slot)
            if entry is None:
                preview = str(messages[-1].get("content", ""))[:160] if messages else ""
                raise CassetteMissError(
                    f"VCR cassette miss for chat ({slot[:16]}...) in {self.cassette_path.name}. "
                    f"Re-record cassette with --record. Last message preview: {preview!r}"
                )
            self.replay_hits += 1
            return _substitute_id_tokens(deepcopy(entry["response"]), ph_to_raw)
        response = await self._require_inner().chat(messages, tools=tools, **kwargs)
        recorded = _substitute_id_tokens(deepcopy(response), raw_to_ph)
        self.entries[slot] = {"op": "chat", "key": slot, "response": recorded}
        self.recorded_count += 1
        return response

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        bare_map = self._id_state["bare_raw_to_ph"] or None
        base_key = request_key("embed", {"texts": texts}, extra_bare_map=bare_map)
        slot = self._lookup_key(base_key)
        if self.mode == "replay":
            entry = self.entries.get(slot)
            if entry is None:
                preview = str(texts[0])[:120]
                raise CassetteMissError(
                    f"VCR cassette miss for embed ({slot[:16]}...) in {self.cassette_path.name}. "
                    f"Re-record cassette with --record. First text preview: {preview!r}"
                )
            self.replay_hits += 1
            return deepcopy(entry["response"])
        vectors = await self._require_inner().embed(texts)
        self.entries[slot] = {"op": "embed", "key": slot, "response": deepcopy(vectors)}
        self.recorded_count += 1
        return vectors
