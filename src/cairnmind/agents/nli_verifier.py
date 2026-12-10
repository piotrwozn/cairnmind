"""Opt-in local CPU ONNX NLI refuse-only verifier (#585).

Design invariants (#534, #585):
- Strictly refuse-only: may return ``"reject"`` (high-confidence contradiction against
  verified citations) or ``"escalate"`` (defer to Tier-2 LLM support judge and names check).
  It never returns ``"accept"`` and never skips the LLM support judge or names check.
- Optional & offline-safe: lazy-imports ``onnxruntime`` and ``tokenizers``; loads local ONNX
  artifacts from ``CAIRNMIND_MODEL_DIR`` or ``<data_dir>/models/nli/`` and verifies optional
  ``sha256.txt``.
- No silent tail truncation: splits premises exceeding ``max_length`` into overlapping token
  windows so negations at the end of a citation window are still evaluated.
- No guessed label ordering: reads ``config.json`` ``id2label`` dynamically and fails closed
  into escalation when missing or invalid.
- Cache-key safe: exposes model identity and combined weights+config digest so switching or
  updating the NLI model invalidates cached verdicts.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from cairnmind.agents.support import support_citations
from cairnmind.config import env_value

RECOMMENDED_NLI_MODEL = "cairnmind/cairnmind-nli-deberta-v3-base-v3"
DEFAULT_VERIFIER = "llm"
VERIFIER_MODES = ("llm", "nli")
CONTRADICTION_THRESHOLD = 0.75
DEFAULT_MAX_LENGTH = 512
CHUNK_STRIDE = 64
NLI_PROMPT_VERSION = "nli-refuse-only-v1"
_REQUIRED_LABELS = frozenset({"entailment", "contradiction", "neutral"})


class NliUnavailable(RuntimeError):
    """Raised when the optional ONNX NLI runtime or local model files are unavailable or invalid."""


@dataclass(frozen=True)
class NliScores:
    entailment: float
    neutral: float
    contradiction: float


@dataclass(frozen=True)
class NliDecision:
    decision: Literal["reject", "escalate"]
    reason: str
    entailment: float = 0.0
    contradiction: float = 0.0
    neutral: float = 0.0
    model_id: str = "nli-unavailable"
    model_digest: str = ""
    truncated: bool = False


def _softmax(logits: list[float]) -> list[float]:
    peak = max(logits)
    exps = [math.exp(value - peak) for value in logits]
    total = sum(exps) or 1.0
    return [value / total for value in exps]


def _normalize_label(raw: str) -> str:
    low = str(raw).strip().lower()
    if "entail" in low:
        return "entailment"
    if "contra" in low:
        return "contradiction"
    if "neut" in low:
        return "neutral"
    return low


def load_label_map(config_path: Path) -> tuple[dict[str, int], dict[str, Any]]:
    """Read ``id2label`` from local ``config.json``; raise ``NliUnavailable`` if missing or invalid."""
    if not config_path.is_file():
        raise NliUnavailable(f"NLI model config.json not found in {config_path.parent}.")
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NliUnavailable(f"Cannot read NLI model config.json: {exc}") from exc
    if not isinstance(cfg, dict) or not isinstance(cfg.get("id2label"), dict):
        raise NliUnavailable("NLI model config.json lacks a valid id2label mapping.")
    parsed: dict[str, int] = {}
    for idx_str, raw_label in cfg["id2label"].items():
        norm = _normalize_label(raw_label)
        if norm in _REQUIRED_LABELS:
            try:
                parsed[norm] = int(idx_str)
            except (TypeError, ValueError) as exc:
                raise NliUnavailable(f"Invalid id2label index {idx_str!r} in config.json.") from exc
    if not _REQUIRED_LABELS.issubset(parsed):
        raise NliUnavailable(f"NLI config.json id2label incomplete: {cfg['id2label']!r}")
    return parsed, cfg


def resolve_nli_model_dir(data_dir: str | Path | None = None) -> Path | None:
    """Locate local ONNX NLI artifacts from ``CAIRNMIND_MODEL_DIR`` or ``<data_dir>/models/nli``."""
    override = env_value("MODEL_DIR")
    if override is not None:
        base = Path(override).expanduser()
        if (base / "model.onnx").is_file():
            return base
        if (base / "nli" / "model.onnx").is_file():
            return base / "nli"
        return base
    if data_dir is not None:
        return Path(data_dir).expanduser() / "models" / "nli"
    return None


def _verify_and_digest(model_dir: Path, model_file: Path, config_file: Path) -> str:
    """Return combined SHA-256 of ``model.onnx`` + ``config.json``; fail on ``sha256.txt`` mismatch."""
    try:
        model_bytes = model_file.read_bytes()
    except OSError as exc:
        raise NliUnavailable(f"Failed to read NLI model weights {model_file.name}: {exc}") from exc
    model_sha = hashlib.sha256(model_bytes).hexdigest()
    checksum_file = model_dir / "sha256.txt"
    if checksum_file.is_file():
        try:
            tokens = checksum_file.read_text(encoding="utf-8").strip().split()
        except (OSError, UnicodeDecodeError) as exc:
            raise NliUnavailable(f"Failed to read NLI checksum file {checksum_file.name}: {exc}") from exc
        if not tokens:
            raise NliUnavailable(f"NLI checksum file {checksum_file.name} is empty.")
        expected = tokens[0].lower()
        if expected != model_sha:
            raise NliUnavailable(
                f"NLI model checksum mismatch for {model_file.name}: "
                f"expected {expected[:12]}, got {model_sha[:12]}."
            )
    combined = hashlib.sha256()
    combined.update(model_bytes)
    combined.update(b"\0")
    try:
        combined.update(config_file.read_bytes())
    except OSError as exc:
        raise NliUnavailable(f"Failed to read NLI config {config_file.name}: {exc}") from exc
    return combined.hexdigest()


class OnnxNliScorer:
    """Lazy CPU-only ONNX Runtime cross-encoder scorer for NLI entailment/contradiction."""

    def __init__(self, model_dir: Path):
        self.model_dir = Path(model_dir)
        model_file = self.model_dir / "model.onnx"
        tokenizer_file = self.model_dir / "tokenizer.json"
        config_file = self.model_dir / "config.json"
        if not model_file.is_file() or not tokenizer_file.is_file() or not config_file.is_file():
            raise NliUnavailable(
                f"Local ONNX NLI artifacts not found in {self.model_dir} "
                "(expected model.onnx, tokenizer.json, and config.json). "
                "Set CAIRNMIND_MODEL_DIR to a local model folder or fall back to Tier-2 LLM."
            )
        self._label_map, cfg = load_label_map(config_file)
        try:
            import onnxruntime as ort  # type: ignore[import-not-found]
            from tokenizers import Tokenizer  # type: ignore[import-not-found]
        except ImportError as exc:
            raise NliUnavailable(
                "Optional ONNX NLI dependencies are not installed; install with `pip install 'cairnmind[nli]'`."
            ) from exc

        raw_max = cfg.get("max_position_embeddings")
        parsed_max = int(raw_max) if isinstance(raw_max, int) and raw_max > 0 else DEFAULT_MAX_LENGTH
        self.max_length = max(32, min(parsed_max, DEFAULT_MAX_LENGTH))
        self.model_digest = _verify_and_digest(self.model_dir, model_file, config_file)
        raw_name = cfg.get("_name_or_path")
        self.model_id = str(raw_name).strip() if isinstance(raw_name, str) and raw_name.strip() else self.model_dir.name
        self.cache_identity = f"{self.model_id}@{self.model_digest[:16]}"
        try:
            self._tokenizer = Tokenizer.from_file(str(tokenizer_file))
            stride = min(CHUNK_STRIDE, max(0, self.max_length // 4))
            self._tokenizer.enable_truncation(max_length=self.max_length, stride=stride, strategy="only_first")
            self._session = ort.InferenceSession(str(model_file), providers=["CPUExecutionProvider"])
            self._input_names = {inp.name for inp in self._session.get_inputs()}
        except NliUnavailable:
            raise
        except Exception as exc:
            raise NliUnavailable(f"Failed to load local ONNX NLI artifacts in {self.model_dir}: {exc}") from exc

    def _run_window(self, encoded) -> NliScores:
        feeds: dict[str, Any] = {
            "input_ids": [encoded.ids],
            "attention_mask": [encoded.attention_mask],
        }
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = [encoded.type_ids]
        outputs = self._session.run(None, feeds)
        first_output: Any = outputs[0]
        raw_logits = [float(value) for value in first_output[0]]
        probs = _softmax(raw_logits)
        return NliScores(
            entailment=probs[self._label_map["entailment"]],
            neutral=probs[self._label_map["neutral"]],
            contradiction=probs[self._label_map["contradiction"]],
        )

    def score_detailed(self, premise: str, hypothesis: str) -> tuple[NliScores, bool]:
        """Score all sliding premise windows against ``hypothesis`` without dropping the tail."""
        hyp_ids = self._tokenizer.encode(hypothesis, add_special_tokens=False).ids
        if len(hyp_ids) >= self.max_length - 16:
            raise ValueError("Hypothesis exceeds NLI window budget")
        encoded = self._tokenizer.encode(premise, hypothesis)
        windows = [encoded, *getattr(encoded, "overflowing", ())]
        window_scores = [self._run_window(win) for win in windows]
        worst_contra = max(window_scores, key=lambda item: item.contradiction)
        aggregated = NliScores(
            entailment=min(item.entailment for item in window_scores),
            neutral=worst_contra.neutral,
            contradiction=worst_contra.contradiction,
        )
        return aggregated, len(windows) > 1

    def score(self, premise: str, hypothesis: str) -> NliScores:
        return self.score_detailed(premise, hypothesis)[0]


_SCORER_CACHE: dict[tuple[str, int, int], OnnxNliScorer] = {}


def load_nli_scorer(data_dir: str | Path | None = None) -> OnnxNliScorer:
    model_dir = resolve_nli_model_dir(data_dir)
    if model_dir is None:
        raise NliUnavailable("No NLI model directory configured.")
    resolved = model_dir.resolve(strict=False)
    model_file = resolved / "model.onnx"
    config_file = resolved / "config.json"
    if not model_file.is_file() or not config_file.is_file():
        raise NliUnavailable(f"Local ONNX NLI artifacts not found in {resolved}.")
    try:
        key = (str(resolved), model_file.stat().st_mtime_ns, config_file.stat().st_mtime_ns)
    except OSError as exc:
        raise NliUnavailable(f"Cannot inspect local ONNX NLI artifacts in {resolved}: {exc}") from exc
    cached = _SCORER_CACHE.get(key)
    if cached is not None:
        return cached
    scorer = OnnxNliScorer(resolved)
    _SCORER_CACHE[key] = scorer
    return scorer


def resolve_scorer_identity(scorer: Any | None = None, data_dir: str | Path | None = None) -> tuple[Any | None, str, int]:
    """Return ``(active_scorer_or_None, cache_identity, max_length)`` without raising."""
    active = scorer
    if active is None:
        try:
            active = load_nli_scorer(data_dir)
        except NliUnavailable:
            return None, "", DEFAULT_MAX_LENGTH
    digest = str(getattr(active, "model_digest", "") or "")
    model_id = str(getattr(active, "cache_identity", "") or "")
    if not model_id:
        base_id = str(getattr(active, "model_id", "") or "custom-nli")
        model_id = f"{base_id}@{digest[:16]}" if digest else base_id
    max_length = int(getattr(active, "max_length", DEFAULT_MAX_LENGTH) or DEFAULT_MAX_LENGTH)
    return active, model_id, max_length


def evaluate_nli_refuse_only(
    question: str,
    answer: str,
    sources: list[dict[str, Any]],
    *,
    evidence: dict[str, dict[str, Any]] | None = None,
    source_text_fn=None,
    scorer: Callable[[str, str], Any] | Any | None = None,
    data_dir: str | Path | None = None,
    contradiction_threshold: float = CONTRADICTION_THRESHOLD,
) -> NliDecision:
    """Run strictly refuse-only CPU NLI over citations using ±4-line context windows (#585).

    Returns ``"reject"`` only when any citation contradicts the answer above ``contradiction_threshold``;
    otherwise returns ``"escalate"`` so the LLM support judge and names check always run.
    """
    citations = support_citations(sources, evidence, source_text_fn=source_text_fn)
    if not citations:
        return NliDecision("escalate", "no_citations")
    if any(item.get("secondary_file") for item in citations):
        return NliDecision("escalate", "secondary_file_requires_llm")

    active_scorer = scorer
    if active_scorer is None:
        try:
            active_scorer = load_nli_scorer(data_dir)
        except NliUnavailable as exc:
            return NliDecision("escalate", f"nli_unavailable: {exc}")

    model_id = str(getattr(active_scorer, "model_id", "custom-nli"))
    model_digest = str(getattr(active_scorer, "model_digest", ""))

    detailed_fn = getattr(active_scorer, "score_detailed", None)
    score_method = getattr(active_scorer, "score", None)
    if callable(detailed_fn):
        call_fn: Callable[[str, str], Any] = detailed_fn
    elif callable(score_method):
        call_fn = score_method
    elif callable(active_scorer):
        call_fn = active_scorer
    else:
        return NliDecision("escalate", "nli_error: UncallableScorer", model_id=model_id, model_digest=model_digest)

    hypothesis = f"Question: {question.strip()}\nAnswer: {answer.strip()}"
    max_entail = 0.0
    max_contra = 0.0
    worst_neutral = 0.0
    any_truncated = False

    for item in citations:
        premise = str(item.get("context") or item.get("quote") or "")
        try:
            raw = call_fn(premise, hypothesis)
        except Exception as exc:  # noqa: BLE001 - fail closed into escalation
            return NliDecision("escalate", f"nli_error: {type(exc).__name__}", model_id=model_id, model_digest=model_digest)

        win_trunc = False
        if isinstance(raw, tuple) and len(raw) == 2:
            raw, win_trunc = raw[0], bool(raw[1])
        any_truncated = any_truncated or win_trunc
        if isinstance(raw, dict):
            scores = NliScores(
                entailment=float(raw.get("entailment", 0.0)),
                neutral=float(raw.get("neutral", 0.0)),
                contradiction=float(raw.get("contradiction", 0.0)),
            )
        elif isinstance(raw, NliScores):
            scores = raw
        else:
            scores = NliScores(
                entailment=float(getattr(raw, "entailment", 0.0)),
                neutral=float(getattr(raw, "neutral", 0.0)),
                contradiction=float(getattr(raw, "contradiction", 0.0)),
            )
        if scores.contradiction > max_contra:
            max_contra = scores.contradiction
            worst_neutral = scores.neutral
        if scores.entailment > max_entail:
            max_entail = scores.entailment

    if max_contra >= contradiction_threshold:
        return NliDecision(
            "reject",
            f"NLI contradiction ({max_contra:.2f} >= {contradiction_threshold:.2f}).",
            entailment=max_entail,
            contradiction=max_contra,
            neutral=worst_neutral,
            model_id=model_id,
            model_digest=model_digest,
            truncated=any_truncated,
        )
    return NliDecision(
        "escalate",
        f"NLI no contradiction (contradiction={max_contra:.2f} < {contradiction_threshold:.2f}); escalating to LLM judge.",
        entailment=max_entail,
        contradiction=max_contra,
        neutral=worst_neutral,
        model_id=model_id,
        model_digest=model_digest,
        truncated=any_truncated,
    )
