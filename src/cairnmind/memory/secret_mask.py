"""Known secrets replaced by [REDACTED]: in the agent journal, and in conversation text before it is indexed (#182).

One string replacement serves both. The agent journal (and the answer log) replaces the secrets it was
given wherever they occur. Ingestion replaces, in the readable view of conversation text (a transcript
line's ``normalized_text``, an archived agent event's, a ``remember`` note's) and in the chunks written
from it, the secrets registered with Cairnmind on this machine and the well-known key shapes of the
secrets gate (#171): the service token, the ArcadeDB password, the keys saved in the credential store,
the values behind the ``env:`` references of the saved connection and memory model profiles, the
credential variables of the environment, private key blocks and the token shapes of
``memory_published_secrets.well_known_spans``. The archived raw text is kept as it was received, so its
SHA-256, the source identity and every passage cut from the raw text stay what they were; a source
whose view changed says so with ``metadata.masked`` and the kinds it replaced, never the values.
"""
from __future__ import annotations

import os

MASK = "[REDACTED]"
REGISTERED = "registered_secret"
# A registered value shorter than this is not looked for in conversation text: an ArcadeDB password like
# "admin" would replace an ordinary word everywhere. The gate of published memory uses the same floor.
MIN_REGISTERED = 8
# A bounded tool result may end in a truncated credential: the journal replaces a prefix of at least this
# many characters at the very end of a text too.
MIN_TRUNCATED = 6
# Ingestion replaces a piece of a registered value cut off at the end of a text, or left at the start of the
# next one when a value is split between two events, only from this length on: a shorter piece is mostly an
# ordinary word or a key's public prefix ("sk-ant", "lm-stu"), and leaves most of a long value unknown.
MIN_FRAGMENT = 12


def replace_known(text: str, ordered) -> str:
    """``text`` with every secret of ``ordered`` (longest first) and a truncated one at its end replaced."""
    for secret in ordered:
        text = text.replace(secret, MASK)
        for length in range(min(len(secret) - 1, len(text)), MIN_TRUNCATED - 1, -1):
            if text.endswith(secret[:length]):
                text = text[:-length] + MASK
                break
    return text


def ordered_secrets(values, minimum: int = 1) -> list[str]:
    """The distinct string values of at least ``minimum`` characters, longest first."""
    return sorted({value for value in values if isinstance(value, str) and len(value) >= minimum},
                  key=len, reverse=True)


def _env_references(rows, environ):
    for row in rows:
        reference = row.get("credential_ref") if isinstance(row, dict) else None
        if isinstance(reference, str) and reference.startswith("env:"):
            value = environ.get(reference[4:])
            if value:
                yield value


def registered_secrets(settings, environ=None) -> list[str]:
    """The secrets registered with Cairnmind on this machine, in no particular order.

    Raises ValueError when the saved keys or the saved profiles cannot be read: what cannot be read cannot be
    kept out, so a caller refuses instead of passing text through unchecked."""
    from cairnmind.agents.api_credentials import CredentialStore, credential_environment_names
    from cairnmind.memory.memory_models import FIELDS, profile
    from cairnmind.terminal.cockpit_state import CockpitState
    environ = os.environ if environ is None else environ
    values = [getattr(settings, "token", None), getattr(settings, "arcade_password", None)]
    values += CredentialStore(settings).registered_values()
    try:
        profiles = CockpitState(settings).load()["profiles"]
    except (OSError, ValueError) as exc:
        raise ValueError(f"the saved connection profiles cannot be read: {exc}") from None
    values += _env_references(profiles, environ)
    values += _env_references([profile(settings, role) for role in FIELDS], environ)
    names = set(credential_environment_names())
    values += [value for name, value in environ.items()
               if name in names or name.endswith(("_API_KEY", "_AUTH_TOKEN", "_GITHUB_TOKEN"))]
    return [value for value in values if isinstance(value, str) and value]


class Masker:
    """Replaces registered secrets and well-known key shapes in conversation text.

    ``mask`` returns the text itself, unchanged, when it holds nothing to replace: a source without a secret
    is written exactly as before."""

    def __init__(self, secrets=()):
        from cairnmind.memory.memory_published_secrets import _visible

        normalized = [_visible(value) for value in secrets if isinstance(value, str)]
        self.secrets = ordered_secrets(normalized, MIN_REGISTERED)

    def spans(self, text: str, fragments: bool = True):
        """(start, end, kind) of everything to replace, possibly overlapping. ``fragments`` also finds a piece
        of a registered value cut off at the end of the text or left at its start."""
        from cairnmind.memory.memory_published_secrets import (
            _PAIR_CONTEXT,
            _PAIR_PASSWORD,
            _PLACEHOLDER,
            _URL_PASSWORD,
            _visible_with_map,
            visible_span,
            well_known_spans,
        )

        visible, pos_map = _visible_with_map(text)

        def _orig_span(vstart: int, vend: int) -> tuple[int, int]:
            return visible_span(pos_map, vstart, vend)

        found = []
        for secret in self.secrets:
            vstart = visible.find(secret)
            while vstart >= 0:
                found.append((*_orig_span(vstart, vstart + len(secret)), REGISTERED))
                vstart = visible.find(secret, vstart + len(secret))
            if not fragments or not visible:
                continue
            for length in range(min(len(secret) - 1, len(visible)), MIN_FRAGMENT - 1, -1):
                if visible.endswith(secret[:length]):
                    found.append((*_orig_span(len(visible) - length, len(visible)), REGISTERED))
                    break
            for length in range(min(len(secret) - 1, len(visible)), MIN_FRAGMENT - 1, -1):
                if visible.startswith(secret[-length:]):
                    found.append((*_orig_span(0, length), REGISTERED))
                    break
        found += [
            (*_orig_span(start, end), kind)
            for kind, start, end in well_known_spans(visible, bounded=True)
            if end > start
        ]
        for match in _URL_PASSWORD.finditer(visible):
            if not _PLACEHOLDER.fullmatch(match.group(1)):
                found.append((*_orig_span(match.start(1), match.end(1)), "connection_password"))
        if _PAIR_CONTEXT.search(visible):
            for match in _PAIR_PASSWORD.finditer(visible):
                if not _PLACEHOLDER.fullmatch(match.group(1)):
                    found.append((*_orig_span(match.start(1), match.end(1)), "connection_password"))
        return found

    def mask(self, text: str, fragments: bool = True) -> tuple[str, list[str]]:
        """(the text with every span replaced by [REDACTED], the sorted kinds replaced)."""
        if not isinstance(text, str) or not text:
            return text, []
        spans = sorted(self.spans(text, fragments))
        if not spans:
            return text, []
        pieces, position = [], 0
        for start, end, _ in spans:
            if start >= position:
                pieces += [text[position:start], MASK]
            elif end <= position:
                continue  # inside a span already replaced
            position = max(position, end)
        pieces.append(text[position:])
        return "".join(pieces), sorted({kind for _, _, kind in spans})

    def mask_lines(self, lines: list[str], *, start: int = 0, end: int | None = None) -> list[str]:
        """Mask ``lines[start:end]`` while matching multi-line patterns across the full line sequence."""
        if not lines:
            return []
        stop = len(lines) if end is None else min(len(lines), end)
        begin = max(0, start)
        if begin >= stop:
            return []
        full = "\n".join(lines)
        multi_spans = sorted(self.spans(full, fragments=False))
        starts: list[int] = []
        offset = 0
        for line in lines:
            starts.append(offset)
            offset += len(line) + 1
        masked: list[str] = []
        for idx in range(begin, stop):
            line = lines[idx]
            if not line:
                masked.append(line)
                continue
            lstart = starts[idx]
            lend = lstart + len(line)
            spans = [
                (max(0, s - lstart), min(len(line), e - lstart))
                for s, e, _ in multi_spans
                if e > lstart and s < lend
            ]
            spans.extend((s, e) for s, e, _ in self.spans(line, fragments=True))
            if not spans:
                masked.append(line)
                continue
            spans.sort()
            pieces, position = [], 0
            for s, e in spans:
                if s >= position:
                    pieces += [line[position:s], MASK]
                elif e <= position:
                    continue
                position = max(position, e)
            pieces.append(line[position:])
            masked.append("".join(pieces))
        return masked


def masked_metadata(metadata: dict, kinds) -> dict:
    """``metadata`` marked as holding a masked view; the same dict object when nothing was replaced."""
    return {**metadata, "masked": True, "masked_kinds": list(kinds)} if kinds else metadata


def ingest_masker(settings) -> Masker:
    """The masker of conversation ingestion on this machine; raises ValueError when secrets cannot be read."""
    return Masker(registered_secrets(settings))


def note_metadata(settings, text: str, metadata: dict) -> dict:
    """The metadata of a ``remember`` note's source: with a masked ``normalized_text``, which indexing reads
    instead of the raw text, when the note holds a known secret; ``metadata`` itself when it holds none."""
    masked, kinds = ingest_masker(settings).mask(text)
    return masked_metadata({**metadata, "normalized_text": masked}, kinds) if kinds else metadata


def indexed_note_metadata(settings, text: str, metadata: dict) -> dict:
    """Mask ``text`` into ``indexed_text`` without adding ``normalized_text`` (for non-chunked kinds like check_output)."""
    masked, kinds = ingest_masker(settings).mask(text)
    return masked_metadata({**metadata, "indexed_text": masked}, kinds) if kinds else metadata
