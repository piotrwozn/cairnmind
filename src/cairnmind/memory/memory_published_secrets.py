"""The secrets gate of published memory (#171): what must never reach a commit, found without a network.

Publication refuses instead of masking. Every text a published file would carry is scanned: record
text, keys, quotes, task criteria, plan titles, goals and constraints, every passage (workspace notes,
review audits, releases) and every string of a source reference. A hit names the file, the field and
the kind of hit, and never any part of the value.

Detected: the secrets registered with Cairnmind on this machine (its service token, the ArcadeDB
password, saved API keys and the credential variables of the environment), private key blocks,
well-known key and token shapes, bearer tokens, connection strings with a password, and long strings
that look random. Personal data (e-mail addresses, phone numbers, the project's own patterns) is off
by default, because records about who owns what legitimately name people; a project turns it on in
`.cairnmind/publication.toml`. Nothing here promises that nothing private can pass.

A person can release one record after reading it: a release names the field, the kind and the SHA-256
of each value it lets through, with a reason, and is published as a source of that record. A
registered secret is never released.
"""
from __future__ import annotations

import hashlib
import importlib
import math
import re
import tomllib
import unicodedata
from typing import Any

REGISTERED = "registered_secret"
PRIVATE_KEY = "private_key"
HIGH_ENTROPY = "high_entropy"
MIN_REGISTERED = 8
MAX_PATTERNS = 20
PERSONAL_KINDS = ("email", "phone")
_PERSONAL = {
    "email": re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,24}\b"),
    # A leading + or at least two separators, so that counts, sizes and times are not taken for numbers.
    "phone": re.compile(r"(?<![\w+-])(?:\+\d{1,3}[ .-]?(?:\(?\d{1,4}\)?[ .-]?){2,5}\d{2,4}"
                        r"|(?!\(?\d{4}-\d{2}-\d{2})\(?\d{2,4}\)?[ .-]\d{2,4}[ .-]\d{2,4}(?:[ .-]\d{2,4})?)(?![\w-])"),
}
# Order matters only where shapes overlap: the first kind to claim a span keeps it.
_SHAPES = (
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{20,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA|AGPA|AIDA|AROA|ANPA|ANVA|APKA)[A-Z0-9]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{20,}")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("azure_storage_key", re.compile(r"AccountKey=[A-Za-z0-9+/]{80,}={0,2}")),
    ("bearer_token", re.compile(
        r"(?i)(?:\bauthorization:\s*+(?:basic|bearer|token)\s++[A-Za-z0-9._~+/:-]{16,}=*"
        r"|\bbearer\s++(?:(?=[A-Za-z._~+/-]*\d)[A-Za-z0-9._~+/-]{16,}=*|[A-Za-z0-9._~+/-]{24,}=*))"
    )),
)
_KEY_BEGIN = re.compile(r"-----BEGIN (?:[A-Z0-9]{1,32} ){0,8}PRIVATE KEY(?: BLOCK)?-----")
_KEY_END = re.compile(r"-----END (?:[A-Z0-9]{1,32} ){0,8}PRIVATE KEY(?: BLOCK)?-----")
# Single PEM/OpenPGP header, optional blank header separator, or base64/CRC24 body line after BEGIN,
# using possessive quantifiers so malformed trailing characters fail in O(1) without backtracking.
_KEY_HEADER_LINE = re.compile(
    r"(?:\r?\n|\\n)[ \t]*+(?:Proc-Type|DEK-Info|Comment|Version|Hash|Charset|MessageID):[ \t]*+[^\r\n\\]*+(?=\r?\n|\\n|$)"
)
_KEY_BLANK_LINE = re.compile(r"(?:\r?\n|\\n)[ \t]*+(?=\r?\n|\\n)")
_KEY_B64_LINE = re.compile(
    r"(?:\r?\n|\\n)[ \t]*+(?:[A-Za-z0-9+/]{16,}={0,2}|[A-Za-z0-9+/]{1,15}={1,2}|=[A-Za-z0-9+/]{4})[ \t]*+(?=\r?\n|\\n|$)"
)
_URL_PASSWORD = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{1,30}://[^\s/:@'\"<>]{1,256}:([^\s/@'\"<>]{1,256})@[^\s/'\"<>]+")
_PAIR_PASSWORD = re.compile(r"(?i)(?:^|[;\s\"'])(?:password|pwd)\s*=\s*([^;\s\"']{4,})")
_PAIR_CONTEXT = re.compile(r"(?i)(?:^|[;\s\"'])(?:server|host|data source|user id|uid|database)\s*=")
_PLACEHOLDER = re.compile(
    r"(?i)^(?:[$<{%\[].*|\*+|x+|\.+|password|passwd|pass|pwd|secret|redacted|\[redacted(?::[a-z0-9_]+)?\])$"
)
_CANDIDATE = re.compile(r"[A-Za-z0-9+/_\-]{32,}={0,2}")
_SRI_DIGEST = re.compile(r"(?:sha256|sha384|sha512)-[A-Za-z0-9+/]{43,88}={0,2}$")
_HEXISH = re.compile(r"[0-9a-fA-F]+")
# Words, identifiers and paths are pieces between separators that are short, hex (a digest or a commit),
# or runs of at least two letters of one case (or a capitalised word) and numbers. The pieces of a
# random string are long and mix cases letter by letter, so it almost never splits like that.
_SEPARATORS = re.compile(r"[/_+=.-]")
_ALNUM_WORD_CHARS = re.compile(r"[A-Za-z0-9]+")
_ISOLATED_LOWER = re.compile(r"(?<![a-z])[a-z](?![a-z])")
_ISOLATED_UPPER_END = re.compile(r"(?<![A-Z])[A-Z](?=$|\d)")


def _is_word_piece(piece: str) -> bool:
    """Return True in linear O(N) time iff ``piece`` matches ``(?:[A-Z]?[a-z]{2,}|[A-Z]{2,}|\\d+)+``."""
    return bool(
        _ALNUM_WORD_CHARS.fullmatch(piece)
        and not _ISOLATED_LOWER.search(piece)
        and not _ISOLATED_UPPER_END.search(piece)
    )
SHORT_PIECE = 6
ENTROPY_BITS = 4.0
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PRIVATE_IP = re.compile(
    r"(?<![\d.])(?:10(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){2}"
    r"|192\.168(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){2})(?![\d.])"
)
MAX_ALLOWLIST_VALUES = 200
MAX_ALLOWLIST_PATTERNS = 50
MAX_INTERNAL_DOMAINS = 50
_RE_CONSTANTS: Any = importlib.import_module("re._constants")
_RE_PARSER: Any = importlib.import_module("re._parser")
_ALLOWLIST_FORBIDDEN_CANARIES = (
    "a",
    "0",
    "A",
    "AKIAIOSFODNN7EXAMPLE",
    "ghp_1234567890abcdefghijklmnopqrstuvwxyzABCD",
    "sk-ant-api03-1234567890abcdefghijklmnopqrstuvwxyz",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456",
    "tok_9F8e7D6c5B4a3Z2y1X0w9V8u7T6s5R4q3",
    "-----BEGIN RSA PRIVATE KEY-----",
    "user@example.com",
    "192.168.10.5",
)


def _has_redos_risk(pattern: str) -> bool:
    """Detect ReDoS risks via CPython regex AST (nested/polynomial/quadratic quantifiers, alternations, backrefs)."""
    try:
        parsed = _RE_PARSER.parse(pattern)
    except re.error:
        return False

    anchored_start = bool(
        len(parsed) > 0
        and parsed[0][0] == _RE_CONSTANTS.AT
        and (
            parsed[0][1] == _RE_CONSTANTS.AT_BEGINNING_STRING
            or (
                parsed[0][1] == _RE_CONSTANTS.AT_BEGINNING
                and not (parsed.state.flags & re.MULTILINE)
            )
        )
    )

    def walk(sub: Any, inside_multi_repeat: bool = False) -> tuple[bool, bool, bool, int, int, int, int]:
        has_var_quant = False
        has_branch = False
        seq_unbounded = 0
        seq_var = 0
        seq_branches = 0
        seq_comb = 1
        last_idx = len(sub) - 1
        for idx, (op, av) in enumerate(sub):
            prev_unbounded = seq_unbounded
            if op in (
                _RE_CONSTANTS.GROUPREF,
                _RE_CONSTANTS.GROUPREF_EXISTS,
                _RE_CONSTANTS.GROUPREF_IGNORE,
                _RE_CONSTANTS.GROUPREF_LOC_IGNORE,
                _RE_CONSTANTS.GROUPREF_UNI_IGNORE,
            ):
                return True, True, True, 0, 0, 0, 1000
            if op in (_RE_CONSTANTS.MAX_REPEAT, _RE_CONSTANTS.MIN_REPEAT, _RE_CONSTANTS.POSSESSIVE_REPEAT):
                min_c, max_c, body = av
                is_multi = max_c == _RE_CONSTANTS.MAXREPEAT or int(max_c) > 1
                is_var = int(min_c) != int(max_c) or is_multi
                is_unbounded = max_c == _RE_CONSTANTS.MAXREPEAT or (int(max_c) - int(min_c)) > 4
                r_found, b_var, b_br, b_unb, b_sv, b_sb, b_comb = walk(body, inside_multi_repeat or is_multi)
                if r_found or (is_multi and (b_var or b_br)) or (is_var and b_sb > 0):
                    return True, True, True, 0, 0, 0, 1000
                if is_var or b_var:
                    has_var_quant = True
                if b_br:
                    has_branch = True
                added_unb = 1 if is_unbounded else b_unb
                if added_unb > 0 and idx < last_idx and not anchored_start:
                    return True, True, True, 0, 0, 0, 1000
                seq_unbounded += added_unb
                seq_var += (1 if is_var else 0) + b_sv
                seq_branches += b_sb
                if max_c == _RE_CONSTANTS.MAXREPEAT:
                    rep_comb = max(16, b_comb)
                else:
                    choices = max(1, int(max_c) - int(min_c) + 1)
                    rep_comb = min(1000, choices * (b_comb ** min(int(max_c), 4)))
                seq_comb = min(1000, seq_comb * rep_comb)
            elif op is _RE_CONSTANTS.ATOMIC_GROUP:
                r_found, b_var, b_br, b_unb, b_sv, b_sb, b_comb = walk(av, inside_multi_repeat)
                if r_found or (b_unb > 0 and idx < last_idx and not anchored_start):
                    return True, True, True, 0, 0, 0, 1000
                if b_var:
                    has_var_quant = True
                if b_br:
                    has_branch = True
                seq_unbounded += b_unb
                seq_var += b_sv
                seq_branches += b_sb
                seq_comb = min(1000, seq_comb * max(1, b_comb))
            elif op is _RE_CONSTANTS.SUBPATTERN:
                r_found, b_var, b_br, b_unb, b_sv, b_sb, b_comb = walk(av[-1], inside_multi_repeat)
                if r_found or (b_unb > 0 and idx < last_idx and not anchored_start):
                    return True, True, has_branch, 0, 0, 0, 1000
                if b_var:
                    has_var_quant = True
                if b_br:
                    has_branch = True
                seq_unbounded += b_unb
                seq_var += b_sv
                seq_branches += b_sb
                seq_comb = min(1000, seq_comb * max(1, b_comb))
            elif op is _RE_CONSTANTS.BRANCH:
                branches = av[1]
                is_choice = len(branches) > 1
                if is_choice:
                    if inside_multi_repeat:
                        return True, True, True, 0, 0, 0, 1000
                    has_branch = True
                max_branch_unb = 0
                max_branch_sv = 0
                max_branch_sb = 0
                branch_comb = 0
                for br in branches:
                    r_found, b_var, _, b_unb, b_sv, b_sb, b_comb = walk(br, inside_multi_repeat)
                    if r_found:
                        return True, True, True, 0, 0, 0, 1000
                    if b_var:
                        has_var_quant = True
                    if b_unb > max_branch_unb:
                        max_branch_unb = b_unb
                    if b_sv > max_branch_sv:
                        max_branch_sv = b_sv
                    if b_sb > max_branch_sb:
                        max_branch_sb = b_sb
                    branch_comb = min(1000, branch_comb + max(1, b_comb))
                if max_branch_unb > 0 and idx < last_idx and not anchored_start:
                    return True, True, True, 0, 0, 0, 1000
                seq_unbounded += max_branch_unb
                seq_var += max_branch_sv
                seq_branches += (1 if is_choice else 0) + max_branch_sb
                seq_comb = min(1000, seq_comb * max(1, branch_comb))
            elif op in (_RE_CONSTANTS.ASSERT, _RE_CONSTANTS.ASSERT_NOT):
                r_found, b_var, b_br, b_unb, b_sv, b_sb, b_comb = walk(av[1], inside_multi_repeat)
                if r_found or (inside_multi_repeat and (b_var or b_br)) or (b_unb > 0 and not anchored_start):
                    return True, True, True, 0, 0, 0, 1000
                seq_unbounded += b_unb
                seq_var += b_sv
                seq_branches += b_sb
                seq_comb = min(1000, seq_comb * max(1, b_comb))
            if prev_unbounded > 0 and not anchored_start:
                return True, True, has_branch, seq_unbounded, seq_var, seq_branches, 1000
            if (
                seq_unbounded >= 2
                or (seq_unbounded >= 1 and seq_var >= 2)
                or seq_var >= 5
                or seq_branches >= 5
                or seq_comb >= 64
            ):
                return True, True, has_branch, seq_unbounded, seq_var, seq_branches, seq_comb
        return False, has_var_quant, has_branch, seq_unbounded, seq_var, seq_branches, seq_comb

    return walk(parsed)[0]


def _compile_safe_regex(raw_pat: str, *, allowlist: bool, error_message: str) -> re.Pattern[str]:
    if _has_redos_risk(raw_pat):
        raise SecretRulesError("regular expression contains unsafe repetition")
    try:
        compiled = re.compile(raw_pat)
    except re.error:
        raise SecretRulesError(error_message) from None
    if compiled.search("") is not None:
        raise SecretRulesError("regular expression must not match empty text")
    if allowlist and any(compiled.search(probe) is not None for probe in _ALLOWLIST_FORBIDDEN_CANARIES):
        raise SecretRulesError("[allowlist] pattern is overly broad")
    return compiled
_REDACT_TAGS = {
    "jwt": "[REDACTED:JWT]",
    "email": "[REDACTED:EMAIL]",
    "phone": "[REDACTED:PHONE]",
    "private_ip": "[REDACTED:IP]",
    "internal_domain": "[REDACTED:DOMAIN]",
}


class SecretRulesError(ValueError):
    """A publication configuration that cannot be used."""


def value_sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _entropy(text):
    counts = {}
    for character in text:
        counts[character] = counts.get(character, 0) + 1
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def random_looking(token: str, entropy_bits: float = ENTROPY_BITS) -> bool:
    """A long string that looks random: never a hex digest, a commit hash, a UUID, a path or an identifier.

    At least 32 characters; not made only of word-like pieces (see _WORDS: this is what keeps SHA-256
    digests, commit hashes, UUIDs, `objects/<digest>` paths and snake_case or CamelCase names out); at
    least two of lower case, upper case and digits; and at least `entropy_bits` bits of entropy per character."""
    if _SRI_DIGEST.fullmatch(token):
        return False
    core = token.strip("=")
    if len(core) < 32 or all(len(piece) <= SHORT_PIECE or _HEXISH.fullmatch(piece) or _is_word_piece(piece)
                             for piece in _SEPARATORS.split(core)):
        return False
    classes = sum((any(c.islower() for c in core), any(c.isupper() for c in core), any(c.isdigit() for c in core)))
    return classes >= 2 and _entropy(core) >= entropy_bits


def _compile_domain_patterns(domains):
    compiled = []
    for raw in domains:
        suffix = raw.lstrip(".").lower()
        escaped = re.escape(suffix)
        compiled.append(re.compile(rf"(?<![A-Za-z0-9._-])(?:[A-Za-z0-9-]+\.)+{escaped}\b", re.IGNORECASE))
    return tuple(compiled)


class Rules:
    """What a scan looks for. Registered secrets exist only on the publishing machine; CI has none."""

    def __init__(self, registered=(), personal=(), patterns=(), *,
                 entropy_bits: float = ENTROPY_BITS,
                 detect_private_ip: bool = False,
                 internal_domains=(),
                 allowlist_values=(),
                 allowlist_sha256=(),
                 allowlist_patterns=()):
        normalized_registered = {
            _visible(value)
            for value in registered
            if isinstance(value, str) and len(value) >= MIN_REGISTERED
        }
        self.registered = sorted(
            {value for value in normalized_registered if len(value) >= MIN_REGISTERED},
            key=len,
            reverse=True,
        )
        self.personal = tuple(kind for kind in PERSONAL_KINDS if kind in personal)
        self.patterns = tuple(patterns)
        self.entropy_bits = float(entropy_bits)
        self.detect_private_ip = bool(detect_private_ip)
        self.internal_domains = tuple(internal_domains)
        self._domain_patterns = _compile_domain_patterns(self.internal_domains)
        self.allowlist_values = frozenset(allowlist_values)
        self.allowlist_sha256 = frozenset(s.lower() for s in allowlist_sha256)
        self.allowlist_patterns = tuple(allowlist_patterns)

    def without_registered(self):
        return Rules((), self.personal, self.patterns,
                     entropy_bits=self.entropy_bits,
                     detect_private_ip=self.detect_private_ip,
                     internal_domains=self.internal_domains,
                     allowlist_values=self.allowlist_values,
                     allowlist_sha256=self.allowlist_sha256,
                     allowlist_patterns=self.allowlist_patterns)

    def with_registered(self, registered):
        return Rules(registered, self.personal, self.patterns,
                     entropy_bits=self.entropy_bits,
                     detect_private_ip=self.detect_private_ip,
                     internal_domains=self.internal_domains,
                     allowlist_values=self.allowlist_values,
                     allowlist_sha256=self.allowlist_sha256,
                     allowlist_patterns=self.allowlist_patterns)

    def is_allowlisted(self, kind: str, value: str) -> bool:
        """Registered secrets are NEVER allowlisted."""
        if kind == REGISTERED:
            return False
        if value in self.allowlist_values or value_sha256(value) in self.allowlist_sha256:
            return True
        if kind == "private_key":
            return False
        return any(pattern.fullmatch(value) or pattern.search(value) for pattern in self.allowlist_patterns)


def load_rules(text: str | None, registered=()) -> Rules:
    """Rules from `.cairnmind/publication.toml`; personal data stays off when the file says nothing.

    [personal]
    detect = ["email", "phone"]
    patterns = [{name = "employee-id", regex = "EMP-[0-9]{6}"}]

    [secrets]
    entropy_bits = 4.0
    detect_private_ip = false
    internal_domains = [".corp.local"]

    [allowlist]
    values = ["example-token-placeholder"]
    sha256 = ["..."]
    patterns = ["^TEST_[A-Z0-9]+$"]
    """
    if text is None:
        return Rules(registered)
    try:
        value = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError):
        raise SecretRulesError("publication.toml is not valid TOML") from None
    allowed_tables = {"personal", "secrets", "allowlist"}
    if set(value) - allowed_tables or any(not isinstance(value.get(t, {}), dict) for t in allowed_tables):
        raise SecretRulesError("publication.toml may hold only [personal], [secrets] and [allowlist] tables")
    personal = value.get("personal", {})
    if set(personal) - {"detect", "patterns"}:
        raise SecretRulesError("[personal] takes only detect and patterns")
    detect, patterns = personal.get("detect", []), personal.get("patterns", [])
    if not isinstance(detect, list) or any(item not in PERSONAL_KINDS for item in detect):
        raise SecretRulesError("[personal] detect lists only \"email\" and \"phone\"")
    if not isinstance(patterns, list) or len(patterns) > MAX_PATTERNS:
        raise SecretRulesError(f"[personal] patterns is a list of at most {MAX_PATTERNS} tables")
    compiled, names = [], set()
    for item in patterns:
        if (not isinstance(item, dict) or set(item) != {"name", "regex"} or not isinstance(item["name"], str)
                or not _NAME.fullmatch(item["name"]) or item["name"] in names or not isinstance(item["regex"], str)
                or not 0 < len(item["regex"]) <= 200):
            raise SecretRulesError("each personal pattern has a distinct lowercase name and a regex of at most "
                                   "200 characters")
        compiled.append((
            f"personal:{item['name']}",
            _compile_safe_regex(
                item["regex"],
                allowlist=False,
                error_message=f"the personal pattern {item['name']} is not a valid regular expression",
            ),
        ))
        names.add(item["name"])

    secrets_cfg = value.get("secrets", {})
    if set(secrets_cfg) - {"entropy_bits", "detect_private_ip", "internal_domains"}:
        raise SecretRulesError("[secrets] takes only entropy_bits, detect_private_ip and internal_domains")
    entropy_bits = secrets_cfg.get("entropy_bits", ENTROPY_BITS)
    if isinstance(entropy_bits, bool) or not isinstance(entropy_bits, (int, float)) or not (2.0 <= float(entropy_bits) <= 8.0):
        raise SecretRulesError("[secrets] entropy_bits must be a number between 2.0 and 8.0")
    detect_private_ip = secrets_cfg.get("detect_private_ip", False)
    if type(detect_private_ip) is not bool:
        raise SecretRulesError("[secrets] detect_private_ip must be a boolean")
    internal_domains = secrets_cfg.get("internal_domains", [])
    if (not isinstance(internal_domains, list) or len(internal_domains) > MAX_INTERNAL_DOMAINS
            or any(not isinstance(d, str) or not d.strip().lstrip(".") or len(d) > 120
                   or any(ch.isspace() for ch in d) for d in internal_domains)):
        raise SecretRulesError(f"[secrets] internal_domains is a list of at most {MAX_INTERNAL_DOMAINS} domain suffixes")

    allow_cfg = value.get("allowlist", {})
    if set(allow_cfg) - {"values", "sha256", "patterns"}:
        raise SecretRulesError("[allowlist] takes only values, sha256 and patterns")
    allow_values = allow_cfg.get("values", [])
    if (not isinstance(allow_values, list) or len(allow_values) > MAX_ALLOWLIST_VALUES
            or any(not isinstance(v, str) or not v for v in allow_values)):
        raise SecretRulesError(f"[allowlist] values is a list of at most {MAX_ALLOWLIST_VALUES} non-empty strings")
    allow_sha = allow_cfg.get("sha256", [])
    if (not isinstance(allow_sha, list) or len(allow_sha) > MAX_ALLOWLIST_VALUES
            or any(not isinstance(s, str) or not _SHA256.fullmatch(s.lower()) for s in allow_sha)):
        raise SecretRulesError(f"[allowlist] sha256 is a list of at most {MAX_ALLOWLIST_VALUES} 64-character hex digests")
    raw_allow_patterns = allow_cfg.get("patterns", [])
    if (not isinstance(raw_allow_patterns, list) or len(raw_allow_patterns) > MAX_ALLOWLIST_PATTERNS
            or any(not isinstance(p, str) or not 0 < len(p) <= 200 for p in raw_allow_patterns)):
        raise SecretRulesError(f"[allowlist] patterns is a list of at most {MAX_ALLOWLIST_PATTERNS} regexes")
    allow_patterns = [
        _compile_safe_regex(
            raw_pat,
            allowlist=True,
            error_message="invalid regular expression in [allowlist] patterns",
        )
        for raw_pat in raw_allow_patterns
    ]

    return Rules(
        registered, detect, compiled,
        entropy_bits=float(entropy_bits),
        detect_private_ip=detect_private_ip,
        internal_domains=internal_domains,
        allowlist_values=allow_values,
        allowlist_sha256=allow_sha,
        allowlist_patterns=allow_patterns,
    )


def _overlaps(span, taken):
    return any(span[0] < end and start < span[1] for start, end in taken)


_FILLER_CODES = frozenset((0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0))


def _is_kana_base(ch: str) -> bool:
    if not ch:
        return False
    code = ord(ch)
    return (0x3040 <= code <= 0x30FF) or (0x31F0 <= code <= 0x31FF) or (0xFF65 <= code <= 0xFF9F)


def _should_strip_mark(ch: str, *, base_ch: str = "") -> bool:
    cat = unicodedata.category(ch)
    if cat in ("Cf", "Me"):
        return True
    code = ord(ch)
    if cat == "Mn":
        # Preserve kana voicing marks (dakuten/handakuten) on kana bases; strip all other Mn marks.
        if 0x3099 <= code <= 0x309A:
            return not _is_kana_base(base_ch)
        return True
    if cat == "Mc":
        return not base_ch or ord(base_ch) < 0x0250 or unicodedata.normalize("NFKC", base_ch).isascii()
    return code in _FILLER_CODES


def _is_invisible_mark(ch: str) -> bool:
    return _should_strip_mark(ch)


def _visible_with_map(text: str) -> tuple[str, list[tuple[int, int]] | None]:
    """Return ``(visible_nfkc_text, span_map)`` stripping invisible/combining marks and NFKC-normalizing.

    ``span_map[i]`` is ``(orig_start, orig_end)`` in ``text`` for character ``i`` of the normalized text,
    or ``None`` when ``text`` is pure ASCII.
    """
    if text.isascii():
        return text, None
    clusters: list[tuple[list[str], int, int]] = []
    for idx, character in enumerate(text):
        if clusters and (unicodedata.combining(character) != 0 or unicodedata.category(character) in ("Mn", "Me", "Mc")):
            prev_chars, start_idx, _ = clusters[-1]
            prev_chars.append(character)
            clusters[-1] = (prev_chars, start_idx, idx + 1)
            continue
        if _should_strip_mark(character):
            continue
        clusters.append(([character], idx, idx + 1))
    out_chars: list[str] = []
    span_map: list[tuple[int, int]] = []
    for cluster_chars, start_idx, end_idx in clusters:
        decomposed = unicodedata.normalize("NFKD", "".join(cluster_chars))
        base_ch = next(
            (
                c
                for c in decomposed
                if unicodedata.category(c) not in ("Mn", "Me", "Mc", "Cf") and ord(c) not in _FILLER_CODES
            ),
            "",
        )
        stripped = "".join(ch for ch in decomposed if not _should_strip_mark(ch, base_ch=base_ch))
        if not stripped:
            continue
        norm = unicodedata.normalize("NFKC", stripped)
        for ch in norm:
            out_chars.append(ch)
            span_map.append((start_idx, end_idx))
    return "".join(out_chars), span_map


def visible_span(span_map: list[tuple[int, int]] | None, start: int, end: int) -> tuple[int, int]:
    """Map `[start, end)` in `_visible_with_map` output back to original string slice bounds."""
    if span_map is None or end <= start:
        return start, end
    return span_map[start][0], span_map[end - 1][1]


def _visible(text: str) -> str:
    """The text normalized to NFC without invisible format/joiner characters (Cf and invisible Mn)."""
    return _visible_with_map(text)[0]


def _key_body_end(text: str, pos: int) -> int:
    while (hdr := _KEY_HEADER_LINE.match(text, pos)) is not None and hdr.end() > pos:
        pos = hdr.end()
    if (blank := _KEY_BLANK_LINE.match(text, pos)) is not None and _KEY_B64_LINE.match(text, blank.end()) is not None:
        pos = blank.end()
    while (b64 := _KEY_B64_LINE.match(text, pos)) is not None and b64.end() > pos:
        pos = b64.end()
    return pos


def private_key_spans(text: str, *, bounded: bool = False):
    """Yield `(start, end)` spans of private key blocks in linear O(N) time."""
    ends: list[re.Match[str]] | None = None
    end_idx = 0
    covered_until = 0
    for begin in _KEY_BEGIN.finditer(text):
        if begin.start() < covered_until:
            continue
        if ends is None:
            ends = list(_KEY_END.finditer(text))
        while end_idx < len(ends) and ends[end_idx].start() < begin.end():
            end_idx += 1
        if end_idx < len(ends):
            span_end = ends[end_idx].end()
            end_idx += 1
        elif bounded:
            span_end = _key_body_end(text, begin.end())
        else:
            span_end = len(text)
        covered_until = span_end
        yield begin.start(), span_end


def well_known_spans(text: str, bounded: bool = False):
    """(kind, start, end) of every private key block and well-known key or token shape in ``text``, in the
    order the scan claims them. Ingestion (#182) replaces exactly these, beside the registered secrets.

    A BEGIN line without its END line claims the rest of the text, which is right for refusing a publication.
    ``bounded`` (ingestion, which rewrites conversation text) ends such a block after the key lines that
    follow its BEGIN line instead, so a message that only names the header keeps the rest of its words."""
    for start, end in private_key_spans(text, bounded=bounded):
        yield PRIVATE_KEY, start, end
    for kind, pattern in _SHAPES:
        for match in pattern.finditer(text):
            yield kind, match.start(), match.end()


def _scan_spans(text: str, rules: Rules, *, claim_overlaps: bool = True) -> list[tuple[str, int, int, str]]:
    """[(kind, orig_start, orig_end, visible_value)] found in `text`, respecting allowlists."""
    visible, pos_map = _visible_with_map(text)
    found: list[tuple[str, int, int, str]] = []
    taken: list[tuple[int, int]] = []

    def claim(kind: str, start: int, end: int):
        if end <= start or (claim_overlaps and _overlaps((start, end), taken)):
            return
        matched = visible[start:end]
        if rules.is_allowlisted(kind, matched):
            return
        if claim_overlaps:
            taken.append((start, end))
        orig_start, orig_end = visible_span(pos_map, start, end)
        found.append((kind, orig_start, orig_end, matched))

    for secret in rules.registered:
        start = visible.find(secret)
        while start >= 0:
            claim(REGISTERED, start, start + len(secret))
            start = visible.find(secret, start + 1)
    for kind, start, end in well_known_spans(visible):
        claim(kind, start, end)
    for match in _URL_PASSWORD.finditer(visible):
        if not _PLACEHOLDER.fullmatch(match.group(1)):
            claim("connection_password", match.start(), match.end())
    if _PAIR_CONTEXT.search(visible):
        for match in _PAIR_PASSWORD.finditer(visible):
            if not _PLACEHOLDER.fullmatch(match.group(1)):
                claim("connection_password", match.start(1), match.end(1))
    for match in _CANDIDATE.finditer(visible):
        if random_looking(match.group(0), entropy_bits=rules.entropy_bits):
            claim(HIGH_ENTROPY, match.start(), match.end())
    if rules.detect_private_ip:
        for match in _PRIVATE_IP.finditer(visible):
            claim("private_ip", match.start(), match.end())
    for pattern in rules._domain_patterns:
        for match in pattern.finditer(visible):
            claim("internal_domain", match.start(), match.end())
    for kind in rules.personal:
        for match in _PERSONAL[kind].finditer(visible):
            claim(kind, match.start(), match.end())
    for kind, pattern in rules.patterns:
        for match in pattern.finditer(visible):
            claim(kind, match.start(), match.end())
    return found


def scan_text(text: str, rules: Rules):
    """[(kind, value)] found in one text. Each span is claimed by the first kind that finds it.

    The scan reads the text as a reader sees it: a secret split by an invisible character is still found."""
    return [(kind, value) for kind, _, _, value in _scan_spans(text, rules)]


def redaction_tag(kind: str) -> str:
    return _REDACT_TAGS.get(kind, "[REDACTED:SECRET]")


def redact_text(text: str, rules: Rules) -> tuple[str, dict[str, int]]:
    """Mask every detected secret/PII span in `text` with `[REDACTED:...]` tags.

    Strictly for opt-in `cairnmind memory snapshot --redact`; NEVER used by `memory publish`.
    Returns `(redacted_text, counts_by_tag)`.
    """
    spans = sorted(_scan_spans(text, rules, claim_overlaps=False), key=lambda item: (item[1], -item[2]))
    if not spans:
        return text, {}
    parts: list[str] = []
    counts: dict[str, int] = {}
    cursor = 0
    for kind, start, end, _ in spans:
        if end <= cursor:
            continue
        tag = redaction_tag(kind)
        if start < cursor:
            parts.append(tag)
        else:
            parts.append(text[cursor:start])
            parts.append(tag)
        counts[tag] = counts.get(tag, 0) + 1
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts), counts


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)


def record_texts(model):
    """(field, text) of every text a published record or plan file carries, named so that a field means the
    same thing in every revision: a release made for one value holds wherever that value stays."""
    for source_id in sorted(model["sources"]):
        source = model["sources"][source_id]
        for text in _strings(source["ref"]):
            yield f"source {source_id} reference", text
        if source["passage"] is not None:
            yield f"source {source_id} passage", source["passage"]
    if model["kind"] == "plan":
        for definition in model["definitions"]:
            yield "title", definition["title"]
            yield "goal", definition["goal"]
            for text in _strings(definition["constraints"]):
                yield "constraints", text
            for text in _strings([step[1] for step in definition["steps"]]):
                yield "steps", text
        return
    for revision in model["revisions"]:
        yield "text", revision["text"]
        yield "key", revision["key"]
        if revision["quote"] is not None:
            yield "quote", revision["quote"]["text"]
        for name in ("step_key", "required_profiles", "acceptance_criteria", "criterion_checks", "scope"):
            for text in _strings(revision.get(name)):
                yield name, text


def releases_of(model):
    """{(field, kind, value_sha256)} that the release sources of a record file let through."""
    from cairnmind.memory.memory_published_format import parse_json, ref_class
    allowed = set()
    for source in model["sources"].values():
        if ref_class(source["ref"]) != "release":
            continue
        release = parse_json(source["passage"])
        if release.get("record_id") != model["id"]:
            continue
        allowed |= {(hit["field"], hit["kind"], hit["value_sha256"]) for hit in release["hits"]
                    if hit["kind"] != REGISTERED}
    return allowed


def model_hits(model, path, rules: Rules, *, released=True):
    """[{path, field, kind, value_sha256}] of one file, without what its releases let through."""
    allowed = releases_of(model) if released and model["kind"] != "plan" else set()
    hits, seen = [], set()
    for field, text in record_texts(model):
        for kind, value in scan_text(text, rules):
            item = (field, kind, value_sha256(value))
            if item in seen or (kind != REGISTERED and item in allowed):
                continue
            seen.add(item)
            hits.append({"path": path, "field": field, "kind": kind, "value_sha256": item[2]})
    return hits


def scan_models(models, rules: Rules | None = None):
    """Every hit in a set of models ({"records", "plans", "paths"}), ordered by path, field and kind."""
    rules = rules or Rules()
    hits = []
    for identifier, model in sorted([*models["records"].items(), *models["plans"].items()]):
        hits += model_hits(model, models["paths"][identifier], rules)
    return sorted(hits, key=lambda hit: (hit["path"], hit["field"], hit["kind"], hit["value_sha256"]))


def described(hit) -> str:
    """A hit as printed: the file, the field and the kind, never the value or its hash."""
    return f"{hit['path']}: {hit['kind'].replace('_', ' ')} in {hit['field']}"


RELEASE_FIELDS = frozenset({"action", "actor", "actor_name", "at", "branch", "commit", "hits", "reason", "record_id"})
MAX_RELEASE_REASON = 2000
MAX_RELEASE_HITS = 100


def _valid_hit(hit) -> bool:
    return (isinstance(hit, dict) and set(hit) == {"field", "kind", "value_sha256"} and isinstance(hit["field"], str)
            and isinstance(hit["kind"], str) and hit["kind"] != REGISTERED and bool(hit["kind"])
            and isinstance(hit["value_sha256"], str) and bool(_SHA256.fullmatch(hit["value_sha256"])))


def release_problem(passage, record_id):
    """Why a release passage cannot stand in the file of `record_id`; None when it can.

    A release is the canonical JSON of {action "release", actor, actor_name, at, branch, commit, hits,
    reason, record_id}, with a reason and at least one hit, sorted, none of them a registered secret."""
    from cairnmind.memory.memory_published_format import (
        J,
        PublishedFormatError,
        canonical_uuid,
        clean_value,
        parse_json,
        timestamp,
    )
    try:
        value = parse_json(passage)
    except PublishedFormatError:
        return "is not JSON"
    if not isinstance(value, dict) or set(value) != RELEASE_FIELDS or value["action"] != "release" \
            or value["actor"] != "local_user" or not clean_value(value) or J(value) != passage:
        return "is not a release as Cairnmind writes it"
    if value["record_id"] != record_id or not canonical_uuid(record_id):
        return "releases another record"
    if not timestamp(value["at"]) or not all(item is None or isinstance(item, str)
                                             for item in (value["actor_name"], value["branch"], value["commit"])):
        return "has no valid time or author"
    reason, hits = value["reason"], value["hits"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_RELEASE_REASON:
        return f"needs a reason of at most {MAX_RELEASE_REASON} characters"
    if (not isinstance(hits, list) or not 1 <= len(hits) <= MAX_RELEASE_HITS or not all(_valid_hit(h) for h in hits)
            or hits != sorted(hits, key=J) or len({J(h) for h in hits}) != len(hits)):
        return "must list the hits it lets through, sorted and distinct; a registered secret is never released"
    return None
