"""The locale files agree with each other and with the code (as Securo's `locales/i18n.test.ts` checks its own)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from securo_wise import i18n
from securo_wise.i18n import LOCALES, texts

SOURCE = Path(__file__).resolve().parent.parent / "securo_wise"


def flat(tree: dict, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in tree.items():
        out |= flat(value, f"{prefix}{key}.") if isinstance(value, dict) else {prefix + key: value}
    return out


def placeholders(text: str) -> list[str]:
    return sorted(re.findall(r"\{\{(\w+)\}\}", text))


def test_there_is_english_which_securo_falls_back_to():
    assert {"en", "pt-BR"} <= set(LOCALES)


def test_every_file_is_named_as_securo_takes_a_language():
    # Securo drops a notification, in every language, over one it doesn't know, so `pt_BR.json` is not loaded.
    assert {path.stem for path in (SOURCE / "locales").iterdir()} == set(LOCALES)


@pytest.mark.parametrize("broken", [
    {}, {"notifications": {"needsReview": {}}}, {"notifications": {"needsReview": {"paidFromSeveral": "{{nome}}"}}},
    {"notifications": "?"},
])
def test_a_language_with_a_missing_or_wrong_text_is_left_out(monkeypatch, broken):
    monkeypatch.setitem(i18n.LOCALES, "es", broken)
    assert set(texts("notifications.needsReview.paidFromSeveral", name="Shop")) == {"en", "pt-BR"}


def told() -> dict[str, str]:
    """The English texts Securo shows each person in their language; the rest are English only."""
    return {key: value for key, value in flat(LOCALES["en"]).items() if key.startswith("notifications.")}


@pytest.mark.parametrize("locale", sorted(set(LOCALES) - {"en"}))
def test_every_language_has_the_notifications_with_the_same_placeholders_as_english(locale):
    other = flat(LOCALES[locale])
    assert other.keys() == told().keys()
    assert {k: placeholders(v) for k, v in other.items()} == {k: placeholders(v) for k, v in told().items()}
    assert all(text.strip() for text in other.values())


def calls() -> list[tuple[str, ast.Call]]:
    """Every `i18n.text(...)` and `i18n.texts(...)` in the plugin, with the function called."""
    return [(node.func.attr, node) for path in SOURCE.glob("*.py") for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "i18n"]


def test_every_text_is_used_and_every_key_in_the_code_exists():
    literals = {node.value for path in SOURCE.glob("*.py") for node in ast.walk(ast.parse(path.read_text()))
                if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    keys = {value for value in literals if re.fullmatch(r"(notifications|transactions|errors)(\.\w+)+", value)}
    assert keys == set(flat(LOCALES["en"]))


def test_each_call_gives_the_values_its_text_needs():
    # A value missing from an error's text would hide the error behind a KeyError.
    english, checked = flat(LOCALES["en"]), 0
    for function, call in calls():
        key = call.args[0]
        if not isinstance(key, ast.Constant):
            continue  # picked just before, in `mapping.review_notes` and `notices.needs_review`: tested there
        checked += 1
        assert sorted(k.arg for k in call.keywords) == sorted(set(placeholders(english[key.value]))), key.value
        assert (function == "texts") == key.value.startswith("notifications."), key.value
    assert checked == len(calls()) - 2


def test_a_value_with_braces_is_left_as_it_is():
    shown = texts("notifications.needsReview.paidFromSeveral", name="{{name}} Shop")
    assert shown["en"].startswith("Wise paid {{name}} Shop from several balances")
    assert set(shown) == set(LOCALES)


def test_a_missing_value_or_key_is_an_error():
    with pytest.raises(KeyError):
        texts("notifications.needsReview.paidFromSeveral")
    with pytest.raises(KeyError):
        texts("notifications.nothing")
