"""A sentence kept with its catalog key, so the layer that shows it can say it in the person's language.

The storage layer imports no user interface, so it cannot translate. A ``Said`` is the English sentence, as it was
before (the text of the exception, the log line, the JSON), that also carries ``template`` (the English sentence with
its ``{names}``, the key of the terminal catalog) and ``values``. The command line looks both up through
``terminal_i18n.tr_said``; the sentences and their Polish are in ``migration_messages``, ``schema_messages``,
``credential_messages`` and ``connect_messages``.
"""
from __future__ import annotations


class Said(str):
    template: str
    values: dict

    def __new__(cls, template: str, **values):
        text = super().__new__(cls, template.format(**values) if values else template)
        text.template, text.values = template, values
        return text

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
