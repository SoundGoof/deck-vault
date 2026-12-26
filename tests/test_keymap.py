import pytest

from deck_vault.keymap import keysym, plan_text
from deck_vault.storage import VaultError


def test_canonical_euro_keysym():
    assert keysym("€") == 0x20ac


def test_swedish_dead_keys_are_committed_by_repetition():
    assert plan_text("a^~`¨´", {ord("a"), 32, 0xfe50, 0xfe51, 0xfe52, 0xfe53, 0xfe57}) == [
        ord("a"), 0xfe52, 0xfe52, 0xfe53, 0xfe53, 0xfe50, 0xfe50, 0xfe57, 0xfe57, 0xfe51, 0xfe51]


def test_direct_symbol_preferred_when_available():
    assert plan_text("^", {ord("^"), 0xfe52, 32}) == [ord("^")]


def test_optional_space_terminator_preserves_desktop_and_direct_caret():
    supported = {ord("z"), 32, 0xfe52}
    assert plan_text("^z", supported, space_dead_keys={"^"}) == [0xfe52, 32, ord("z")]
    assert plan_text("^z", supported) == [0xfe52, 0xfe52, ord("z")]
    assert plan_text("^", supported | {ord("^")}, space_dead_keys={"^"}) == [ord("^")]
    with pytest.raises(VaultError, match="Nothing was typed"):
        plan_text("^", {0xfe52}, space_dead_keys={"^"})


def test_spacing_accents_use_explicit_composition():
    assert plan_text("´ ¨", {0xb4, 0xa8, 32, 0xfe51, 0xfe57}) == [0xfe51, 0xfe51, 32, 0xfe57, 0xfe57]


def test_unrepresentable_password_fails_before_any_typing():
    with pytest.raises(VaultError, match="Nothing was typed"):
        plan_text("aaa🦊", {ord("a"), 32})
