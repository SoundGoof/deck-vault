import json

import pytest

from deck_vault.hotp import generate, MAX_COUNTER
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError

MASTER = "HOTP test master password"
SECRET = b"12345678901234567890"


def test_rfc4226_vectors_and_leading_zeroes():
    assert [generate(SECRET, counter) for counter in range(10)] == [
        "755224", "287082", "359152", "969429", "338314", "254676", "287922", "162583", "399871", "520489"]
    assert generate(SECRET, 30) == "026920"
    for counter in (-1, True, MAX_COUNTER + 1):
        with pytest.raises(ValueError):
            generate(SECRET, counter)


@pytest.fixture
def vault(tmp_path):
    value = Vault(tmp_path / "data")
    value.initialize(MASTER)
    value.put("password-3", "existing password")
    value.create_hotp("duo")
    value.data["hotp"]["duo"]["secret"] = SECRET.hex()
    value.save()
    return value


class Keyboard:
    ready = True
    def __init__(self):
        self.calls = []
    def pump(self):
        pass
    def screen_locked(self):
        return False
    def type_text(self, code, enter):
        self.calls.append((code, enter))


def test_encrypted_tokens_export_and_password_preservation(vault):
    raw = vault.path.read_text()
    assert SECRET.hex() not in raw and "duo" not in raw
    assert "secret" not in vault.hotp_tokens()[0]
    with pytest.raises(VaultError):
        vault.export_hotp("duo", "wrong")
    serial, secret, counter = vault.export_hotp("duo", MASTER).split(",")
    assert serial.startswith("DV") and len(serial) <= 128
    assert secret == SECRET.hex() and counter == "0"
    with pytest.raises(VaultError, match="already exists"):
        vault.create_hotp("duo")
    vault.lock()
    with pytest.raises(VaultError):
        vault.hotp_tokens()
    vault.unlock(MASTER)
    assert vault.get("password-3")["secret"] == "existing password"
    assert vault.hotp_tokens()[0]["counter"] == 0


def test_counter_commits_before_typing_and_survives_restart(vault):
    class Observe(Keyboard):
        def type_text(self, code, enter):
            restored = Vault(vault.path.parent)
            restored.unlock(MASTER)
            assert restored.hotp_tokens()[0]["counter"] == 1
            assert restored.history()[0]["result"] == "requested"
            super().type_text(code, enter)
    keyboard = Observe()
    agent = Agent(vault, keyboard)
    agent.dispatch({"command": "hotp-type", "name": "duo", "enter": True})
    assert keyboard.calls == [("755224", True)]
    assert vault.history()[0]["result"] == "typed"
    assert "755224" not in json.dumps(vault.history())
    vault.lock()
    vault.unlock(MASTER)
    keyboard = Keyboard()
    Agent(vault, keyboard).dispatch({"command": "hotp-type", "name": "duo"})
    assert keyboard.calls == [("287082", False)]


def test_failed_typing_consumes_counter_but_failed_preflight_does_not(vault):
    keyboard = Keyboard()
    keyboard.ready = False
    agent = Agent(vault, keyboard)
    with pytest.raises(VaultError, match="Enable keyboard"):
        agent.dispatch({"command": "hotp-type", "name": "duo"})
    assert vault.hotp_tokens()[0]["counter"] == 0
    assert vault.history() == []
    keyboard.ready = True
    def fail(code, enter):
        raise OSError("disconnected")
    keyboard.type_text = fail
    with pytest.raises(VaultError, match="counter was advanced"):
        agent.dispatch({"command": "hotp-type", "name": "duo"})
    assert vault.hotp_tokens()[0]["counter"] == 1
    assert vault.history()[0]["result"] == "failed"


@pytest.mark.parametrize("after_commit", [False, True])
def test_uncertain_storage_failure_locks_and_never_types(vault, monkeypatch, after_commit):
    save = vault.save
    def fail():
        if after_commit:
            save()
        raise OSError("disk error")
    monkeypatch.setattr(vault, "save", fail)
    keyboard = Keyboard()
    with pytest.raises(VaultError, match="Nothing was typed"):
        Agent(vault, keyboard).dispatch({"command": "hotp-type", "name": "duo"})
    assert keyboard.calls == []
    assert vault.status()["locked"]
    vault.unlock(MASTER)
    assert vault.hotp_tokens()[0]["counter"] == int(after_commit)


def test_resync_three_codes_atomic_and_logged_without_codes(vault):
    assert vault.resync_hotp("duo") == ["755224", "287082", "359152"]
    assert vault.hotp_tokens()[0]["counter"] == 3
    event = vault.history()[0]
    assert event["result"] == "resync" and event["count"] == 3 and event["counter"] == 0
    assert "755224" not in json.dumps(event)
    assert vault.reserve_hotp("duo")[0] == "969429"


def test_counter_exhaustion_never_wraps(vault):
    vault.data["hotp"]["duo"]["counter"] = MAX_COUNTER
    vault.save()
    with pytest.raises(VaultError, match="exhausted"):
        vault.resync_hotp("duo")
    assert len(vault.reserve_hotp("duo")[0]) == 6
    with pytest.raises(VaultError, match="exhausted"):
        vault.reserve_hotp("duo")


def test_enter_setting_and_delete_require_unlock(vault):
    vault.set_hotp_enter("duo", True)
    vault.set_repeat_block(0)  # This test types the same token twice in a row.
    keyboard = Keyboard()
    agent = Agent(vault, keyboard)
    agent.dispatch({"command": "hotp-type", "name": "duo"})
    agent.dispatch({"command": "hotp-type", "name": "duo", "enter": False})
    assert keyboard.calls == [("755224", True), ("287082", False)]
    with pytest.raises(VaultError):
        vault.delete_hotp("duo", "wrong")
    vault.delete_hotp("duo", MASTER)
    assert vault.hotp_tokens() == []
    assert vault.get("password-3")["secret"] == "existing password"


def test_cli_csv_is_private_and_never_prints_secret(vault, tmp_path, monkeypatch, capsys):
    from deck_vault import cli
    agent = Agent(vault)
    monkeypatch.setattr(cli, "hidden_prompt", lambda label: MASTER)
    monkeypatch.setattr(cli, "rpc", lambda command, **fields: agent.dispatch({"command": command, **fields}))
    output = tmp_path / "duo.csv"
    cli.main(["hotp-export", "duo", str(output)])
    assert output.read_text().strip() == vault.export_hotp("duo", MASTER)
    assert output.stat().st_mode & 0o777 == 0o600
    assert SECRET.hex() not in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["hotp-export", "duo", str(output)])
    link = tmp_path / "link.csv"
    link.symlink_to(output)
    with pytest.raises(SystemExit):
        cli.main(["hotp-export", "duo", str(link)])
