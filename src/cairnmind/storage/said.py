"""A sentence kept with its catalog key, so the layer that shows it can say it in the person's language.

The storage layer imports no user interface, so it cannot translate. A ``Said`` is the English sentence, as it was
before (the text of the exception, the log line, the JSON), that also carries ``template`` (the English sentence with
its ``{names}``, the key of the terminal catalog) and ``values``. The command line looks both up through
``terminal_i18n.tr_said``; the sentences and their Polish are in ``migration_messages``, ``schema_messages``,
``credential_messages`` and ``connect_messages``.
"""
from __future__ import annotations

import string
from typing import Any

_MAX_WIRE_DEPTH = 8
_SCALAR_TYPES = (str, int, float, bool, type(None))


class Said(str):
    template: str
    values: dict[str, Any]
    _from_wire: bool = False

    def __new__(cls, template: str, **values):
        text = super().__new__(cls, template.format(**values) if values else template)
        text.template, text.values = template, values
        return text

    @staticmethod
    def _wire_value(value: Any) -> Any:
        if isinstance(value, Said):
            return value.to_wire()
        if isinstance(value, _SCALAR_TYPES):
            return value
        return str(value)

    def to_wire(self) -> dict[str, Any]:
        """Serialize this ``Said`` (and nested ``Said`` values) into a plain JSON-safe dictionary."""
        return {
            "template": self.template,
            "values": {name: self._wire_value(val) for name, val in self.values.items()},
        }

    @classmethod
    def from_wire(cls, payload: Any, *, _depth: int = 0) -> Said | None:
        """Reconstruct a ``Said`` from untrusted JSON, returning ``None`` on malformed or unsafe templates."""
        if _depth > _MAX_WIRE_DEPTH or not isinstance(payload, dict) or set(payload) != {"template", "values"}:
            return None
        template, raw_values = payload["template"], payload["values"]
        if not isinstance(template, str) or not isinstance(raw_values, dict):
            return None
        try:
            fields: list[str] = []
            for _, field_name, format_spec, conversion in string.Formatter().parse(template):
                if field_name is None:
                    continue
                if not field_name.isidentifier() or conversion is not None or format_spec != "":
                    return None
                fields.append(field_name)
        except ValueError:
            return None
        converted: dict[str, Any] = {}
        for key, val in raw_values.items():
            if not isinstance(key, str) or not key.isidentifier():
                return None
            if isinstance(val, dict):
                nested = cls.from_wire(val, _depth=_depth + 1)
                if nested is None:
                    return None
                converted[key] = nested
            elif isinstance(val, _SCALAR_TYPES):
                converted[key] = val
            else:
                return None
        if any(field not in converted for field in fields):
            return None
        try:
            rebuilt = cls(template, **converted)
        except (KeyError, ValueError, TypeError):
            return None
        rebuilt._from_wire = True
        return rebuilt

    @staticmethod
    def of(exc: BaseException) -> str:
        """The sentence of an exception, still a ``Said`` when it was raised as one (``str(exc)`` is plain text)."""
        return exc.args[0] if exc.args and isinstance(exc.args[0], Said) else str(exc)

    @classmethod
    def joined(cls, separator: str, parts) -> Said:
        """The parts one after the other; each part that is a ``Said`` is said in the language of the whole."""
        parts = list(parts)
        return cls(separator.join(f"{{p{index}}}" for index in range(len(parts))),
                   **{f"p{index}": part for index, part in enumerate(parts)})
