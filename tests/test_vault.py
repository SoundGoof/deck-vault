import json
from types import SimpleNamespace

import pytest

from deck_vault.storage import Vault, VaultError
from deck_vault.service import Agent
from deck_vault.portal import Keyboard, keysym

MASTER = "a long test master password"


@pytest.fixture
def vault(tmp_path):
    vault = Vault(tmp_path / "vault")
    vault.initialize(MASTER)
    return vault


def test_encrypted_roundtrip_and_permissions(vault):
    vault.put("email", "Unique Secret åäö! 🦊", True)
    raw = vault.path.read_text()
    assert "email" not in raw and "Unique Secret" not in raw and MASTER not in raw
    assert vault.path.stat().st_mode & 0o777 == 0o600
    assert vault.path.parent.stat().st_mode & 0o777 == 0o700
    vault.lock()
    with pytest.raises(VaultError, match="locked"):
        vault.get("email")
    vault.unlock(MASTER)
    assert vault.get("email") == {"secret": "Unique Secret åäö! 🦊", "enter": True, "comment": ""}


def test_wrong_password_and_tampering(vault):
    vault.put("email", "test password")
    with pytest.raises(VaultError, match="Wrong"):
        vault.unlock("wrong password")
    assert vault.status()["locked"]
    record = json.loads(vault.path.read_text())
    record["ciphertext"] = ("B" if record["ciphertext"][0] == "A" else "A") + record["ciphertext"][1:]
    vault.path.write_text(json.dumps(record))
    with pytest.raises(VaultError):
        vault.unlock(MASTER)


def test_single_file_format_version(vault):
    record = json.loads(vault.path.read_text())
    assert sorted(record) == ["ciphertext", "nonce", "salt", "version"] and record["version"] == 1
    vault.path.write_text(json.dumps(record | {"version": 2}))
    with pytest.raises(VaultError, match="damaged vault"):
        vault.unlock(MASTER)
    assert vault.status()["locked"]


def test_idle_lock_status_polling_does_not_extend_session(vault):
    clock = [0]
    vault.clock = lambda: clock[0]
    vault.touch()
    clock[0] = 299
    assert not vault.status()["locked"]
    vault.entries()
    clock[0] = 300
    assert vault.status()["locked"]


def test_disable_idle_lock_persists_and_screen_lock_still_locks(vault):
    clock = [0]
    vault.clock = lambda: clock[0]
    vault.touch()
    agent = Agent(vault)
    agent.dispatch({"command": "timeout", "seconds": 0})
    vault.lock()
    vault.unlock(MASTER)
    clock[0] = 10 * 86400
    assert vault.status()["timeout"] == 0
    assert not vault.status()["locked"]
    # The actual desktop signal handler locks independently of idle expiry
    # and does not require a keyboard permission session.
    keyboard = Keyboard.__new__(Keyboard)
    keyboard.on_lock = vault.lock
    keyboard.session = None
    for active in (False, True):
        keyboard.screen_changed(None, None, None, None, None,
                                SimpleNamespace(unpack=lambda: (active,)))
        assert vault.status()["locked"] == active
    vault.unlock(MASTER)
    agent.dispatch({"command": "timeout", "seconds": 30})
    clock[0] += 29
    assert not vault.status()["locked"]
    clock[0] += 1
    assert vault.status()["locked"]


def test_invalid_idle_timeouts(vault):
    for seconds in (-1, 1, 29, 86401, False, True, None, "0", 0.0):
        with pytest.raises(VaultError, match="Idle auto-lock"):
            vault.set_timeout(seconds)
    assert vault.status()["timeout"] == 300


@pytest.mark.parametrize("secret", ["", "line\nbreak", "\r", "\t", "\x1b[31m", "\x00", "\u2028", "x" * 4097])
def test_rejects_terminal_control_characters(vault, secret):
    with pytest.raises(VaultError):
        vault.put("bad", secret)


def test_enter_overrides_and_locked_typing(vault):
    class Keyboard:
        session = True
        calls = []

        def pump(self):
            pass

        def type_text(self, secret, enter):
            self.calls.append((secret, enter))
    keyboard = Keyboard()
    agent = Agent(vault, keyboard)
    vault.put("example", "abc!", True, "Never type this comment")
    vault.set_repeat_block(0)  # This test types the same password twice in a row.
    agent.dispatch({"command": "type", "name": "example"})
    agent.dispatch({"command": "type", "name": "example", "enter": False})
    vault.put("example", "abc!", False)
    agent.dispatch({"command": "type", "name": "example", "enter": True})
    assert keyboard.calls == [("abc!", True), ("abc!", False), ("abc!", True)]
    agent.dispatch({"command": "lock"})
    with pytest.raises(VaultError, match="locked"):
        agent.dispatch({"command": "type", "name": "example"})
    assert len(keyboard.calls) == 3


def test_no_secret_read_api(vault):
    vault.put("test", "secret")
    agent = Agent(vault)
    assert agent.dispatch({"command": "list"}) == [{"name": "test", "enter": False, "comment": ""}]
    with pytest.raises(VaultError):
        agent.dispatch({"command": "get", "name": "test"})


def test_persistence_failure_rolls_back(vault, monkeypatch):
    vault.put("test", "original")
    def failed_save():
        raise OSError("disk full")
    monkeypatch.setattr(vault, "save", failed_save)
    with pytest.raises(OSError):
        vault.put("test", "replacement")
    assert vault.get("test")["secret"] == "original"
    with pytest.raises(OSError):
        vault.delete("test")
    assert vault.get("test")["secret"] == "original"
    with pytest.raises(OSError):
        vault.set_timeout(60)
    assert vault.status()["timeout"] == 300


def test_existing_vault_not_overwritten(vault):
    original = vault.path.read_bytes()
    with pytest.raises(VaultError, match="already"):
        vault.initialize("different master password")
    assert vault.path.read_bytes() == original


def test_rename_is_atomic_preserves_password_and_rejects_collisions(vault, monkeypatch):
    vault.put("original", "Keep this secret", True, "Keep this comment")
    agent = Agent(vault)
    agent.dispatch({"command": "put", "original_name": "original", "name": "renamed",
                    "secret": None, "enter": True})
    assert vault.entries() == [{"name": "renamed", "enter": True, "comment": "Keep this comment"}]
    assert vault.get("renamed")["secret"] == "Keep this secret"
    vault.lock()
    vault.unlock(MASTER)
    assert vault.get("renamed")["secret"] == "Keep this secret"
    vault.put("occupied", "Other secret")
    before = vault.path.read_bytes()
    with pytest.raises(VaultError, match="already exists"):
        vault.put("occupied", None, original_name="renamed")
    with pytest.raises(VaultError, match="No password"):
        vault.put("target", "Should not create", original_name="missing")
    with pytest.raises(VaultError, match="printable name"):
        vault.put("", None, original_name="renamed")
    assert vault.path.read_bytes() == before
    def failed_save():
        raise OSError("disk full")
    with monkeypatch.context() as failure:
        failure.setattr(vault, "save", failed_save)
        with pytest.raises(OSError):
            vault.put("failed-rename", None, True, original_name="renamed")
    assert vault.get("renamed") == {"secret": "Keep this secret", "enter": True, "comment": "Keep this comment"}
    assert vault.get("occupied")["secret"] == "Other secret"
    assert "failed-rename" not in [entry["name"] for entry in vault.entries()]
    assert vault.path.read_bytes() == before


def test_unicode_keysyms():
    assert keysym("!") == 33
    assert keysym("å") == 0xe5
    assert keysym("🦊") == 0x0101f98a


def test_unsafe_directory(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(VaultError):
        Vault(tmp_path / "link")
