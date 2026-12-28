"""A bouncing or double-pressed button must not type the same secret again."""
import pytest

from deck_vault import cli
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError

MASTER = "repeat block test master"


class Keyboard:
    ready = True

    def __init__(self):
        self.calls = []

    def pump(self):
        pass

    def screen_locked(self):
        return False

    def type_text(self, text, enter):
        self.calls.append(text)


@pytest.fixture
def vault(tmp_path):
    vault = Vault(tmp_path / "data")
    vault.initialize(MASTER)
    vault.put("mail", "Mail test secret")
    vault.put("bank", "Bank test secret")
    vault.set_buttons({"1": "mail", "2": "bank", "3": None, "4": None, "5": None})
    vault.create_hotp("duo")
    return vault


@pytest.fixture
def agent(vault):
    agent = Agent(vault, Keyboard())
    agent.now = 100.0
    agent.clock = lambda: agent.now
    return agent


def results(vault):
    return [(event["name"], event["result"]) for event in reversed(vault.history())]


def test_same_password_is_not_typed_again_within_the_block(vault, agent):
    assert vault.status()["repeat_block"] == vault.repeat_block() == 2
    agent.dispatch({"command": "type-slot", "slot": 1})
    # The press that waited in line while typing, and one made a little later by name.
    for request in ({"command": "type-slot", "slot": 1}, {"command": "type", "name": "mail"}):
        agent.now += 0.9
        with pytest.raises(VaultError, match="Blocked"):
            agent.dispatch(request)
    assert agent.keyboard.calls == ["Mail test secret"]
    assert results(vault) == [("mail", "typed"), ("mail", "blocked"), ("mail", "blocked")]
    # Another password is not held back, and the first one is free again after the block.
    agent.dispatch({"command": "type-slot", "slot": 2})
    agent.now += 0.2
    agent.dispatch({"command": "type-slot", "slot": 1})
    assert agent.keyboard.calls == ["Mail test secret", "Bank test secret", "Mail test secret"]


def test_block_counts_from_the_end_of_typing_and_covers_failed_typing(vault, agent):
    def slow(text, enter):
        agent.now += 30  # Typing took a while; the queued press arrives right after it.
        raise RuntimeError("keyboard went away")
    agent.keyboard.type_text = slow
    with pytest.raises(RuntimeError):
        agent.dispatch({"command": "type", "name": "mail"})
    agent.now += 1.9
    with pytest.raises(VaultError, match="Blocked"):
        agent.dispatch({"command": "type", "name": "mail"})
    assert results(vault) == [("mail", "failed"), ("mail", "blocked")]


def test_blocked_token_keeps_its_counter(vault, agent):
    agent.dispatch({"command": "hotp-type", "name": "duo"})
    with pytest.raises(VaultError, match="Blocked"):
        agent.dispatch({"command": "hotp-type", "name": "duo"})
    assert len(agent.keyboard.calls) == 1
    assert vault.hotp_tokens()[0]["counter"] == 1
    assert [(event["result"], event.get("kind")) for event in vault.history()] == [("blocked", "hotp"), ("typed", "hotp")]
    agent.now += 2
    agent.dispatch({"command": "hotp-type", "name": "duo"})
    assert vault.hotp_tokens()[0]["counter"] == 2


def test_block_time_is_a_saved_setting(vault, agent):
    agent.dispatch({"command": "repeat-block", "seconds": 1.5})
    vault.lock()
    assert vault.status()["repeat_block"] is None
    vault.unlock(MASTER)
    assert vault.status()["repeat_block"] == 1.5
    agent.dispatch({"command": "type", "name": "mail"})
    agent.now += 1.4
    with pytest.raises(VaultError, match="Blocked"):
        agent.dispatch({"command": "type", "name": "mail"})
    agent.now += 0.1
    agent.dispatch({"command": "type", "name": "mail"})
    agent.dispatch({"command": "repeat-block", "seconds": 0})
    agent.dispatch({"command": "type", "name": "mail"})
    assert len(agent.keyboard.calls) == 3
    for seconds in (-1, 60.5, True, "2", None, float("nan"), float("inf")):
        with pytest.raises(VaultError, match="between 0"):
            vault.set_repeat_block(seconds)
    assert vault.repeat_block() == 0
    # A vault written before the setting existed, or holding nonsense, uses the default.
    for stored in (None, "soon", -3):
        vault.data.pop("repeat_block", None)
        if stored is not None:
            vault.data["repeat_block"] = stored
        assert vault.repeat_block() == 2


def test_failed_save_keeps_the_old_block_time(vault, monkeypatch):
    def fail():
        raise OSError("disk full")
    monkeypatch.setattr(vault, "save", fail)
    with pytest.raises(OSError):
        vault.set_repeat_block(5)
    assert "repeat_block" not in vault.data
    vault.data["repeat_block"] = 3
    with pytest.raises(OSError):
        vault.set_repeat_block(5)
    assert vault.repeat_block() == 3


def test_cli_sets_the_block_time(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "rpc", lambda command, **fields: calls.append((command, fields)))
    cli.main(["repeat-block", "1.5"])
    cli.main(["repeat-block", "0"])
    assert calls == [("repeat-block", {"seconds": 1.5}), ("repeat-block", {"seconds": 0.0})]
