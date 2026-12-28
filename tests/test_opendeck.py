import copy

import pytest

from contextlib import contextmanager
import json

from deck_vault import opendeck
from deck_vault.opendeck import (bottom_row, commands, desktop_layout, hotp_button, install_decks,
                                 vault_buttons_installed, BLANK_BUTTON_IMAGE)
from deck_vault.storage import VaultError


def profile():
    return {"keys": [{"action": {"uuid": "com.amansprojects.starterpack.runcommand"},
                      "context": "Keypad.0.0", "settings": {"down": "existing command"},
                      "states": [{"text": "existing"}]}] + [None] * 14,
            "infobars": [], "sliders": []}


def test_five_password_layout():
    original = profile()
    before = copy.deepcopy(original)
    updated = bottom_row(original, "/tmp/app folder/deck-vault")
    assert original == before
    assert updated["keys"][:8] == before["keys"][:8]
    assert [k["context"] for k in updated["keys"][10:]] == [f"Keypad.{10 + i}.0" for i in range(5)]
    for slot in range(1, 6):
        assert updated["keys"][9 + slot]["settings"]["down"] == f"'/tmp/app folder/deck-vault' type-slot {slot}"
        assert updated["keys"][9 + slot]["states"][0]["text_override"] == f"Pass\n{slot}"
    assert updated["keys"][8]["settings"]["down"].endswith(" gui")
    assert updated["keys"][9]["settings"]["down"].endswith(" lock")
    assert updated["infobars"] == before["infobars"]


def test_occupied_bottom_row_refused():
    original = profile()
    original["keys"][14] = {"settings": {"down": "important existing action"}}
    with pytest.raises(VaultError, match="occupied"):
        bottom_row(original, "/tmp/deck-vault")


def test_controls_use_rightmost_free_second_row_keys_and_preserve_actions():
    original = profile()
    for index in (5, 9):
        original["keys"][index] = {"settings": {"down": "important existing action"}}
    before = copy.deepcopy(original)
    updated = bottom_row(original, "/tmp/deck-vault")
    assert original == before
    assert all(updated["keys"][i] == before["keys"][i] for i in (0, 1, 2, 3, 4, 5, 6, 9))
    assert [updated["keys"][i]["settings"]["down"] for i in (7, 8)] == ["/tmp/deck-vault gui", "/tmp/deck-vault lock"]
    assert [updated["keys"][i]["context"] for i in (7, 8)] == ["Keypad.7.0", "Keypad.8.0"]
    for i in (7, 8, *range(10, 15)):
        assert updated["keys"][i]["states"][0]["image_override"] == BLANK_BUTTON_IMAGE


def test_refuses_without_two_free_second_row_keys_or_template():
    original = profile()
    for index in (5, 6, 7, 8):
        original["keys"][index] = {"settings": {"down": "important existing action"}}
    with pytest.raises(VaultError, match="Two free"):
        bottom_row(original, "/tmp/deck-vault")
    original = profile()
    original["keys"][0]["action"]["uuid"] = "another.plugin.action"
    with pytest.raises(VaultError, match="No Run Command"):
        bottom_row(original, "/tmp/deck-vault")


def test_hotp_second_row_preserves_every_existing_action():
    original = bottom_row(profile(), "/tmp/deck-vault")
    updated = hotp_button(original, "/tmp/app folder/deck-vault")
    assert all(updated["keys"][i] == original["keys"][i] for i in range(15) if i != 5)
    assert updated["keys"][5]["settings"]["down"] == "'/tmp/app folder/deck-vault' hotp-type duo"
    assert updated["keys"][5]["context"] == "Keypad.5.0"
    with pytest.raises(VaultError, match="occupied"):
        hotp_button(updated, "/tmp/deck-vault")
    with pytest.raises(VaultError, match="second-row"):
        hotp_button(original, "/tmp/deck-vault", index=0)


def test_keys_named_by_column_and_row_are_renamed_to_their_slot():
    """0.1.0 wrote "Keypad.<column>.<row>"; OpenDeck needs "Keypad.<slot>.0" to redraw a pressed key."""
    template = profile()["keys"][0]
    right = hotp_button(bottom_row(empty_profile(), "/tmp/deck-vault", template), "/tmp/deck-vault")
    assert desktop_layout(right, "/tmp/deck-vault", hotp="duo") is None
    wrong = copy.deepcopy(right)
    wrong["keys"][0] = copy.deepcopy(template)
    wrong["keys"][6] = {**copy.deepcopy(template), "context": "Keypad.9.9"}
    for index in (5, 8, 9, *range(10, 15)):
        wrong["keys"][index]["context"] = f"Keypad.{index % 5}.{index // 5}"
        wrong["keys"][index]["states"][0].update(image="0.svg", image_override="0-user.svg")
    before = copy.deepcopy(wrong)
    updated = desktop_layout(wrong, "/tmp/deck-vault", hotp="duo")
    assert wrong == before
    # Its own keys get the slot's name and a fresh picture; other people's keys are left alone.
    assert updated["keys"][5:6] + updated["keys"][8:] == right["keys"][5:6] + right["keys"][8:]
    assert updated["keys"][:5] + updated["keys"][6:8] == before["keys"][:5] + before["keys"][6:8]
    assert desktop_layout(updated, "/tmp/deck-vault", hotp="duo") is None
    assert opendeck.renamed(wrong, "/tmp/another/deck-vault") is wrong


def empty_profile():
    return {"keys": [None] * 15, "infobars": [], "sliders": []}


def test_empty_deck_borrows_another_decks_run_command_key():
    with pytest.raises(VaultError, match="No Run Command"):
        bottom_row(empty_profile(), "/tmp/deck-vault")
    template = profile()["keys"][0]
    updated = bottom_row(empty_profile(), "/tmp/deck-vault", template)
    assert [key["settings"]["down"] for key in updated["keys"][8:]] == [
        "/tmp/deck-vault gui", "/tmp/deck-vault lock", *(f"/tmp/deck-vault type-slot {slot}" for slot in range(1, 6))]
    assert updated["keys"][:8] == [None] * 8
    assert all(key["states"][0]["image"] == BLANK_BUTTON_IMAGE for key in updated["keys"][8:])
    assert vault_buttons_installed(updated, "/tmp/deck-vault")
    assert not vault_buttons_installed(updated, "/tmp/another/deck-vault")
    assert not vault_buttons_installed(empty_profile(), "/tmp/deck-vault")
    assert commands(updated)[:9] == [None] * 8 + [["/tmp/deck-vault", "gui"]]
    with_token = hotp_button(empty_profile(), "/tmp/deck-vault", template=template)
    assert commands(with_token)[5] == ["/tmp/deck-vault", "hotp-type", "duo"]
    with pytest.raises(VaultError, match="No Run Command"):
        hotp_button(empty_profile(), "/tmp/deck-vault")


@pytest.fixture
def decks(tmp_path):
    """OpenDeck's files for two decks: one with the user's own actions at home, one new and empty at work."""
    config = tmp_path / "profiles"
    for serial, content in (("HOME", profile()), ("WORK", empty_profile())):
        (config / f"sd-{serial}").mkdir(parents=True)
        (config / f"sd-{serial}.json").write_text(json.dumps({"selected_profile": "Default"}))
        (config / f"sd-{serial}/Default.json").write_text(json.dumps(content))
    return config


def load(path):
    return json.loads(path.read_text())


def layout(deck):
    return [" ".join(command[1:]) if command else ("other" if key else "") for command, key in zip(commands(deck), deck["keys"])]


def files(config):
    return {path: path.read_bytes() for path in config.rglob("*") if path.is_file()}


VAULT_LAYOUT = ["", "", "", "", "", "hotp-type duo", "", "", "gui", "lock",
                *(f"type-slot {slot}" for slot in range(1, 6))]


def test_every_deck_gets_its_own_selected_profile_and_no_other_profile_is_touched(decks):
    before = files(decks)
    plan = install_decks(decks, "/tmp/deck-vault", hotp="duo", write=False)
    assert {state for state, _ in plan.values()} == {"pending"}
    assert files(decks) == before  # A plan edits nothing.
    done = install_decks(decks, "/tmp/deck-vault", hotp="duo")
    assert {serial: state for serial, (state, _) in done.items()} == {"HOME": "installed", "WORK": "installed"}
    for serial in ("HOME", "WORK"):
        assert load(decks / f"sd-{serial}.json") == {"selected_profile": "Deck Vault"}
        assert layout(load(decks / f"sd-{serial}/Deck Vault.json")) == VAULT_LAYOUT
        assert (decks / f"sd-{serial}/Default.json").read_bytes() == before[decks / f"sd-{serial}/Default.json"]
    assert not list(decks.rglob("*.bak"))  # Nothing that existed was edited.
    assert {state for state, _ in install_decks(decks, "/tmp/deck-vault", hotp="duo").values()} == {"current"}


def test_rerun_respects_a_profile_the_user_selected_and_adds_a_token_later(decks):
    install_decks(decks, "/tmp/deck-vault")
    assert "hotp-type duo" not in layout(load(decks / "sd-WORK/Deck Vault.json"))
    # Selecting Default again in OpenDeck is the user's choice; a re-run leaves it alone.
    (decks / "sd-WORK.json").write_text(json.dumps({"selected_profile": "Default"}))
    assert {state for state, _ in install_decks(decks, "/tmp/deck-vault").values()} == {"current"}
    assert load(decks / "sd-WORK.json") == {"selected_profile": "Default"}
    before = (decks / "sd-WORK/Deck Vault.json").read_bytes()
    outcomes = install_decks(decks, "/tmp/deck-vault", hotp="duo", only="WORK")
    assert list(outcomes) == ["WORK"] and outcomes["WORK"][0] == "installed"
    assert layout(load(decks / "sd-WORK/Deck Vault.json")) == VAULT_LAYOUT
    backups = list(decks.rglob("*.bak"))  # An existing profile is backed up before it is changed.
    assert len(backups) == 1 and backups[0].read_bytes() == before
    assert "hotp-type duo" not in layout(load(decks / "sd-HOME/Deck Vault.json"))
    custom = install_decks(decks, "/tmp/deck-vault", profile="Passwords", only="HOME")
    assert custom["HOME"][0] == "installed" and load(decks / "sd-HOME.json") == {"selected_profile": "Passwords"}
    assert vault_buttons_installed(load(decks / "sd-HOME/Passwords.json"), "/tmp/deck-vault")


def test_new_deck_borrows_a_template_and_problem_decks_are_left_alone(decks):
    with pytest.raises(VaultError, match="Known: HOME, WORK"):
        install_decks(decks, "/tmp/deck-vault", only="GARAGE")
    with pytest.raises(VaultError, match="knows no Stream Deck yet"):
        install_decks(decks / "missing", "/tmp/deck-vault")
    (decks / "sd-ODD").mkdir()
    (decks / "sd-ODD.json").write_text(json.dumps({"selected_profile": "../Default"}))
    (decks / "sd-BROKEN").mkdir()
    (decks / "sd-BROKEN.json").write_text("not json")
    (decks / "sd-TAKEN").mkdir()
    (decks / "sd-TAKEN.json").write_text(json.dumps({"selected_profile": "Default"}))
    taken = empty_profile()
    taken["keys"][12] = {"settings": {"down": "important existing action"}}
    (decks / "sd-TAKEN/Deck Vault.json").write_text(json.dumps(taken))
    before = files(decks)
    outcomes = install_decks(decks, "/tmp/deck-vault")
    # WORK has no Run Command key of its own; HOME's is borrowed as the template.
    assert outcomes["HOME"][0] == outcomes["WORK"][0] == "installed"
    assert outcomes["ODD"][0] == outcomes["BROKEN"][0] == "skipped"
    assert outcomes["TAKEN"][0] == "skipped" and "occupied" in outcomes["TAKEN"][1]
    after = files(decks)
    assert all(after[path] == data for path, data in before.items() if "HOME" not in str(path) and "WORK" not in str(path))
    for name in ("", "a/b", "..", ".hidden"):
        assert install_decks(decks, "/tmp/deck-vault", profile=name, only="HOME")["HOME"][0] == "skipped"
    (decks / "sd-HOME/Default.json").write_text(json.dumps(empty_profile()))
    (decks / "sd-HOME/Deck Vault.json").unlink()
    (decks / "sd-WORK/Deck Vault.json").unlink()
    alone = install_decks(decks, "/tmp/deck-vault", only="WORK")
    assert alone["WORK"][0] == "skipped" and "No Run Command" in alone["WORK"][1]


def test_opendeck_is_only_stopped_when_a_profile_needs_editing(decks, monkeypatch):
    stops = []

    @contextmanager
    def stopped():
        stops.append("stopped")
        yield
    monkeypatch.setattr(opendeck, "opendeck_stopped", stopped)
    outcomes = opendeck.install(decks, "/tmp/deck-vault")
    assert stops == ["stopped"] and outcomes["WORK"][0] == "installed"
    outcomes = opendeck.install(decks, "/tmp/deck-vault")
    assert stops == ["stopped"] and {state for state, _ in outcomes.values()} == {"current"}


def test_one_layout_covers_vault_buttons_and_the_optional_token_button():
    template = profile()["keys"][0]
    assert desktop_layout(empty_profile(), "/tmp/deck-vault", template) is not None
    full = desktop_layout(empty_profile(), "/tmp/deck-vault", template, hotp="duo")
    assert commands(full)[5:] == [["/tmp/deck-vault", "hotp-type", "duo"], None, None,
                                  ["/tmp/deck-vault", "gui"], ["/tmp/deck-vault", "lock"],
                                  *(["/tmp/deck-vault", "type-slot", str(slot)] for slot in range(1, 6))]
    assert desktop_layout(full, "/tmp/deck-vault", template, hotp="duo") is None
    assert desktop_layout(full, "/tmp/deck-vault", template) is None
    # Asking for the token later adds just that button; a second token gets its own.
    later = desktop_layout(bottom_row(empty_profile(), "/tmp/deck-vault", template), "/tmp/deck-vault", hotp="duo")
    assert commands(later) == commands(full)
    second = desktop_layout(full, "/tmp/deck-vault", hotp="work")
    assert commands(second)[6] == ["/tmp/deck-vault", "hotp-type", "work"] and commands(second)[5] == commands(full)[5]
    # All or nothing: with no room for the token, the vault buttons are not installed either.
    crowded = empty_profile()
    for index in (5, 6, 7):
        crowded["keys"][index] = {"settings": {"down": "important existing action"}}
    before = copy.deepcopy(crowded)
    with pytest.raises(VaultError, match="No free second-row button"):
        desktop_layout(crowded, "/tmp/deck-vault", template, hotp="duo")
    assert crowded == before
