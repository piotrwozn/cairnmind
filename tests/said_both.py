"""Check a sentence of the storage layer in both languages: the same facts and the same commands (#579)."""
import re

from cairnmind.storage.said import Said
from cairnmind.terminal.terminal_i18n import tr_said

COMMANDS = re.compile(r"`[^`]+`|--[a-z][a-z-]*")


def both(refusal, *facts):
    """(English, Polish) of an exception or a ``Said``: the English is the text it always had, and every fact is in both."""
    text = refusal.args[0] if isinstance(refusal, BaseException) else refusal
    assert isinstance(text, Said), repr(text)
    english, polish = tr_said(text, "en"), tr_said(text, "pl")
    assert english == str(text) == str(refusal)
    assert polish != english and "{" not in polish and "}" not in polish, polish
    for fact in facts:
        assert str(fact) in english and str(fact) in polish, (fact, english, polish)
    assert sorted(COMMANDS.findall(polish)) == sorted(COMMANDS.findall(english)), (english, polish)
    return english, polish
