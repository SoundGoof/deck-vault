import pytest

from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError


@pytest.fixture
def vault(tmp_path):
    value = Vault(tmp_path / "data")
    value.initialize("history test master password")
    value.put("private entry name", "never log this password")
    return value


class Keyboard:
    def pump(self):
        pass

    def type_text(self, secret, enter):
        pass


def test_history_survives_restart_and_is_encrypted(vault):
    agent = Agent(vault, Keyboard())
    agent.dispatch({"command": "type", "name": "private entry name"})
    events = agent.dispatch({"command": "history"})
    assert len(events) == 1
    assert events[0]["result"] == "typed"
    assert events[0]["timestamp"].endswith("+00:00")
    assert events[0]["name"] == "private entry name"
    assert "never log this password" not in str(events)
    assert "private entry name" not in vault.path.read_text()
    vault.lock()
    with pytest.raises(VaultError, match="locked"):
        vault.history()
    vault.unlock("history test master password")
    assert vault.history() == events


def test_failed_input_is_logged(vault):
    class Failed(Keyboard):
        def type_text(self, secret, enter):
            raise VaultError("Desktop unavailable")
    with pytest.raises(VaultError, match="Desktop"):
        Agent(vault, Failed()).dispatch({"command": "type", "name": "private entry name"})
    assert vault.history()[0]["result"] == "failed"


def test_lock_during_typing_leaves_persisted_unknown_outcome(vault):
    class Locked(Keyboard):
        def type_text(self, secret, enter):
            vault.lock()
            raise VaultError("Desktop locked")
    with pytest.raises(VaultError):
        Agent(vault, Locked()).dispatch({"command": "type", "name": "private entry name"})
    vault.unlock("history test master password")
    assert vault.history()[0]["result"] == "requested"


def test_history_failure_prevents_typing(vault, monkeypatch):
    calls = []
    class Capture(Keyboard):
        def type_text(self, secret, enter):
            calls.append(True)
    def fail():
        raise OSError("disk full")
    monkeypatch.setattr(vault, "save", fail)
    with pytest.raises(VaultError, match="Nothing was typed"):
        Agent(vault, Capture()).dispatch({"command": "type", "name": "private entry name"})
    assert calls == []
    assert vault.history() == []


def test_old_vault_without_history_and_latest_first(vault):
    vault.data.pop("history")
    assert vault.history() == []
    first = vault.begin_use("private entry name")
    second = vault.begin_use("private entry name")
    assert [event["id"] for event in vault.history()] == [second, first]
    assert len(vault.history(1)) == 1
    with pytest.raises(VaultError):
        vault.history(0)


@pytest.mark.parametrize("purpose", ["show", "copy"])
def test_secret_retrieval_is_logged_and_requires_unlock(vault, purpose):
    agent = Agent(vault)
    request = {"command": "get-secret", "name": "private entry name", "purpose": purpose}
    assert agent.dispatch(request) == "never log this password"
    events = vault.history()
    assert events[0]["result"] == "retrieved-for-" + purpose
    assert "never log this password" not in str(events)
    vault.lock()
    with pytest.raises(VaultError, match="locked"):
        agent.dispatch(request)
    vault.unlock("history test master password")
    assert vault.history() == events


@pytest.mark.parametrize("failed_save", [1, 2])
def test_secret_not_returned_when_audit_write_fails(vault, monkeypatch, failed_save):
    save = vault.save
    count = 0
    def failing_save():
        nonlocal count
        count += 1
        if count == failed_save:
            raise OSError("disk full")
        save()
    monkeypatch.setattr(vault, "save", failing_save)
    with pytest.raises(VaultError):
        Agent(vault).dispatch({"command": "get-secret", "name": "private entry name", "purpose": "copy"})


def test_secret_retrieval_rejects_invalid_purpose_and_locked_desktop(vault):
    with pytest.raises(VaultError, match="show or copy"):
        Agent(vault).dispatch({"command": "get-secret", "name": "private entry name", "purpose": "other"})
    class Locked(Keyboard):
        def screen_locked(self):
            return True
    with pytest.raises(VaultError, match="Desktop is locked"):
        Agent(vault, Locked()).dispatch({"command": "get-secret", "name": "private entry name", "purpose": "copy"})
    assert vault.status()["locked"]
