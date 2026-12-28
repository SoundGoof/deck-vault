import pytest

from deck_vault import cli
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError


@pytest.fixture
def vault(tmp_path):
    vault = Vault(tmp_path / "data")
    vault.initialize("button mapping test master")
    for i in range(1, 7):
        vault.put(f"password-{i}", f"Test secret {i}", enter=i % 2 == 0)
    assert vault.buttons() == {str(i): None for i in range(1, 6)}
    vault.set_buttons({str(i): f"password-{i}" if i <= 3 else None for i in range(1, 6)})
    return vault


def test_assign_rename_delete_and_restart(vault):
    assert vault.buttons() == {str(i): f"password-{i}" if i <= 3 else None for i in range(1, 6)}
    agent = Agent(vault)
    agent.dispatch({"command": "assign", "slot": 2, "name": "password-5"})
    assert vault.button_name(2) == "password-5"
    vault.put("Work", None, True, original_name="password-5")
    assert vault.button_name(2) == "Work"
    assert len(vault.entries()) == 6
    vault.lock()
    with pytest.raises(VaultError, match="locked"):
        vault.buttons()
    vault.unlock("button mapping test master")
    assert vault.button_name(2) == "Work"
    vault.delete("Work")
    vault.put("Work", "A different password")
    with pytest.raises(VaultError, match="unassigned"):
        vault.button_name(2)
    assert "Work" not in vault.path.read_text()


def test_rename_and_delete_follow_assignments(vault):
    vault.put("Renamed", None, original_name="password-1")
    assert vault.button_name(1) == "Renamed"
    vault.delete("password-2")
    vault.put("password-2", "New unrelated secret")
    with pytest.raises(VaultError, match="unassigned"):
        vault.button_name(2)


def test_mapping_validation_and_write_failure_rollback(vault, monkeypatch):
    original = vault.buttons()
    for invalid in ({}, original | {"1": "missing"}, original | {"1": []}):
        with pytest.raises(VaultError):
            vault.set_buttons(invalid)
        assert vault.buttons() == original
    def fail():
        raise OSError("Disk full")
    monkeypatch.setattr(vault, "save", fail)
    for operation in (lambda: vault.set_buttons(original | {"1": "password-5"}),
                      lambda: vault.put("Renamed", None, original_name="password-1"),
                      lambda: vault.delete("password-1")):
        with pytest.raises(OSError):
            operation()
        assert vault.buttons() == original
        assert vault.get("password-1")["secret"] == "Test secret 1"
        assert "Renamed" not in vault.data["entries"]


def test_slot_typing_uses_assignment_enter_and_history(vault):
    calls = []
    class Keyboard:
        def pump(self):
            pass
        def type_text(self, text, enter):
            calls.append((text, enter))
    agent = Agent(vault, Keyboard())
    vault.set_repeat_block(0)  # This test types the same password twice in a row.
    agent.dispatch({"command": "assign", "slot": 1, "name": "password-6"})
    agent.dispatch({"command": "type-slot", "slot": 1})
    agent.dispatch({"command": "type-slot", "slot": 1, "enter": False})
    assert calls == [("Test secret 6", True), ("Test secret 6", False)]
    assert all(event["name"] == "password-6" and event["result"] == "typed" for event in vault.history())
    agent.dispatch({"command": "assign", "slot": 1, "name": None})
    for slot in (1, 6, True, "1"):
        with pytest.raises(VaultError):
            agent.dispatch({"command": "type-slot", "slot": slot})
    vault.lock()
    with pytest.raises(VaultError, match="locked"):
        agent.dispatch({"command": "type-slot", "slot": 2})
    assert len(calls) == 2


def test_missing_slots_read_as_unassigned(vault):
    vault.data["buttons"] = {"1": "password-6", "2": None, "3": "password-1"}
    vault.save()
    agent = Agent(vault)
    assert vault.buttons() == {"1": "password-6", "2": None, "3": "password-1", "4": None, "5": None}
    agent.dispatch({"command": "assign", "slot": 4, "name": "password-4"})
    agent.dispatch({"command": "assign", "slot": 5, "name": "password-5"})
    vault.lock()
    vault.unlock("button mapping test master")
    assert vault.button_name(1) == "password-6"
    assert vault.button_name(4) == "password-4"
    assert vault.button_name(5) == "password-5"
    vault.put("New name", None, original_name="password-5")
    assert vault.button_name(5) == "New name"
    vault.delete("password-4")
    with pytest.raises(VaultError, match="unassigned"):
        vault.button_name(4)


def test_cli_assignment_and_typing(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "rpc", lambda command, **fields: calls.append((command, fields)))
    cli.main(["assign", "5", "Work email"])
    cli.main(["assign", "3"])
    cli.main(["type-slot", "5", "--no-enter"])
    cli.main(["buttons"])
    assert calls == [("assign", {"slot": 5, "name": "Work email"}),
                     ("assign", {"slot": 3, "name": None}),
                     ("type-slot", {"slot": 5, "enter": False}), ("buttons", {})]
