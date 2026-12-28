import pytest
import socket

from deck_vault.service import Agent, send_message, read_message
from deck_vault.storage import Vault, VaultError


@pytest.fixture
def vault(tmp_path):
    value = Vault(tmp_path / "vault")
    value.initialize("temporary keyboard selection master")
    value.put("legacy", "Temporary test password")
    return value


def test_keyboard_choice_persists_through_edit_rename_and_unlock(vault):
    assert vault.get("legacy").get("typing_backend", "desktop") == "desktop"
    agent = Agent(vault)
    agent.dispatch({"command": "put", "name": "legacy", "secret": None, "typing_backend": "serial"})
    # Inline edits and clients that omit the new field must preserve the choice.
    agent.dispatch({"command": "put", "name": "legacy", "secret": None, "comment": "Changed comment", "enter": True})
    vault.put("Renamed", None, True, original_name="legacy")
    vault.lock()
    vault.unlock("temporary keyboard selection master")
    assert vault.get("Renamed") == {"secret": "Temporary test password", "enter": True,
                                     "comment": "Changed comment", "typing_backend": "serial"}
    assert vault.entries()[0]["typing_backend"] == "serial"
    assert "typing_backend" not in vault.path.read_text()
    vault.put("Renamed", None, typing_backend="desktop")
    assert vault.get("Renamed").get("typing_backend", "desktop") == "desktop"


def test_invalid_choice_and_write_failure_leave_entry_intact(vault, monkeypatch):
    before = vault.get("legacy")
    for invalid in ("unknown", "", 1, [], {}):
        with pytest.raises(VaultError, match="keyboard"):
            vault.put("legacy", None, typing_backend=invalid)
        assert vault.get("legacy") == before
    def fail():
        raise OSError("Disk full")
    monkeypatch.setattr(vault, "save", fail)
    with pytest.raises(OSError):
        vault.put("legacy", None, typing_backend="serial")
    assert vault.get("legacy") == before


def test_serial_failure_never_falls_back_for_direct_or_slot_typing(vault, monkeypatch):
    calls = []
    class Keyboard:
        def pump(self):
            pass
        def type_text(self, text, enter):
            calls.append((text, enter))
        def screen_locked(self):
            return False
    agent = Agent(vault, Keyboard())
    class FailedSerial:
        def type_text(self, *args):
            raise VaultError("USB disconnected")
    monkeypatch.setattr(agent, "serial_input", lambda: FailedSerial())
    vault.put("legacy", None, typing_backend="serial")
    vault.set_repeat_block(0)  # This test types the same password several times in a row.
    agent.dispatch({"command": "assign", "slot": 1, "name": "legacy"})
    for request in ({"command": "type", "name": "legacy"}, {"command": "type-slot", "slot": 1}):
        with pytest.raises(VaultError, match="disconnected"):
            agent.dispatch(request)
    assert calls == []
    assert len(vault.history()) == 2
    assert all(event["result"] == "failed" for event in vault.history())
    vault.put("legacy", None, True, typing_backend="desktop")
    agent.dispatch({"command": "type-slot", "slot": 1})
    assert calls == [("Temporary test password", True)]


def test_serial_layout_routing_and_screen_lock(vault, monkeypatch):
    calls = []
    class Desktop:
        locked = False
        def pump(self):
            pass
        def screen_locked(self):
            return self.locked
        def type_text(self, *args):
            raise AssertionError("Must not use desktop typing")
    class Serial:
        def type_text(self, text, enter, layout, guard):
            guard()
            calls.append((text, enter, layout))
    desktop = Desktop()
    agent = Agent(vault, desktop)
    monkeypatch.setattr(agent, "serial_input", lambda: Serial())
    agent.dispatch({"command": "put", "name": "legacy", "secret": None,
                    "typing_backend": "serial", "serial_layout": "us"})
    agent.dispatch({"command": "assign", "slot": 5, "name": "legacy"})
    agent.dispatch({"command": "type-slot", "slot": 5, "enter": True})
    assert calls == [("Temporary test password", True, "us")]
    assert vault.history()[0]["result"] == "typed"
    vault.put("Renamed", None, original_name="legacy")
    vault.lock()
    vault.unlock("temporary keyboard selection master")
    assert vault.get("Renamed")["serial_layout"] == "us"
    assert vault.entries()[0]["serial_layout"] == "us"
    desktop.locked = True
    with pytest.raises(VaultError, match="locked"):
        agent.dispatch({"command": "type-slot", "slot": 5})
    assert len(calls) == 1
    assert vault.status()["locked"]


@pytest.mark.parametrize("layout", ["xx", 123, [], ""])
def test_invalid_serial_layout_preserves_password(vault, layout):
    before = vault.get("legacy")
    with pytest.raises(VaultError, match="layout"):
        vault.put("legacy", None, serial_layout=layout)
    assert vault.get("legacy") == before


def test_lock_request_is_serviced_during_serial_typing(vault, monkeypatch, tmp_path):
    class Desktop:
        def pump(self):
            pass
        def screen_locked(self):
            return False
    agent = Agent(vault, Desktop())
    vault.put("legacy", None, typing_backend="serial")
    with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as client:
        path = str(tmp_path / "guard.sock")
        server.bind(path)
        server.listen()
        agent.server = server
        class Serial:
            def type_text(self, text, enter, layout, guard):
                guard()
                client.connect(path)
                send_message(client, {"command": "lock"})
                guard()
                raise AssertionError("Must stop after lock")
        monkeypatch.setattr(agent, "serial_input", lambda: Serial())
        with pytest.raises(VaultError, match="locked"):
            agent.dispatch({"command": "type", "name": "legacy"})
        assert read_message(client)["ok"]
        assert vault.status()["locked"]
    vault.unlock("temporary keyboard selection master")
    assert vault.history()[0]["result"] == "requested"


def test_serial_port_selection_persists_and_overrides_environment(vault, monkeypatch):
    monkeypatch.setenv("DECK_VAULT_SERIAL_PORT", "/dev/ttyUSB8")
    agent = Agent(vault)
    assert agent.serial_input().port == "/dev/ttyUSB8"
    agent.dispatch({"command": "serial-port", "port": "/dev/serial/by-id/test-adapter"})
    assert agent.serial_input().port == "/dev/serial/by-id/test-adapter"
    assert "test-adapter" not in vault.path.read_text()
    vault.lock()
    assert vault.status()["serial_port"] is None
    with pytest.raises(VaultError):
        agent.dispatch({"command": "serial-port", "port": "auto"})
    vault.unlock("temporary keyboard selection master")
    assert agent.serial_input().port == "/dev/serial/by-id/test-adapter"
    agent.dispatch({"command": "serial-port", "port": "auto"})
    assert agent.serial_input().port == "auto"


@pytest.mark.parametrize("port", [None, 1, "", "ttyUSB0", "/tmp/port", "/dev/../tmp/port", "/dev/tty\nUSB0"])
def test_invalid_serial_port_preserves_setting(vault, port):
    vault.set_serial_port("/dev/ttyUSB1")
    with pytest.raises(VaultError, match="port"):
        vault.set_serial_port(port)
    assert vault.status()["serial_port"] == "/dev/ttyUSB1"


def test_serial_port_save_failure_restores_setting(vault, monkeypatch):
    def fail():
        raise OSError("disk full")
    monkeypatch.setattr(vault, "save", fail)
    with pytest.raises(OSError):
        vault.set_serial_port("/dev/ttyUSB1")
    assert "serial_port" not in vault.data


def test_serial_port_cli_routes_to_agent(monkeypatch, capsys):
    from deck_vault import cli
    calls = []
    monkeypatch.setattr(cli, "rpc", lambda command, **fields: calls.append((command, fields)))
    cli.main(["serial-port", "/dev/ttyUSB3"])
    cli.main(["serial-ports"])
    assert calls == [("serial-port", {"port": "/dev/ttyUSB3"}), ("serial-ports", {})]


def test_serial_inventory_requires_unlock_and_never_opens_port(vault, monkeypatch):
    from deck_vault import serial_keyboard
    ports = [{"port": "/dev/ttyUSB1", "candidate": True}]
    monkeypatch.setattr(serial_keyboard, "serial_ports", lambda: ports)
    agent = Agent(vault)
    vault.set_serial_port("/dev/ttyUSB1")
    assert agent.dispatch({"command": "serial-ports"}) == {"ports": ports, "port": "/dev/ttyUSB1"}
    vault.lock()
    with pytest.raises(VaultError):
        agent.dispatch({"command": "serial-ports"})
