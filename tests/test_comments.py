import pytest

from deck_vault import cli
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError

MASTER = "a long test master password"


def test_comment_encryption_legacy_entries_and_updates(tmp_path, monkeypatch):
    vault = Vault(tmp_path / "vault")
    vault.initialize(MASTER)
    # Existing vault entries have no comment field and need no migration.
    vault.data["entries"]["legacy"] = {"secret": "Original password", "enter": True}
    vault.save()
    agent = Agent(vault)
    assert agent.dispatch({"command": "list"}) == [{"name": "legacy", "enter": True, "comment": ""}]
    agent.dispatch({"command": "comment", "name": "legacy", "comment": "Private account description åäö"})
    assert "Private account description" not in vault.path.read_text()
    vault.lock()
    with pytest.raises(VaultError, match="locked"):
        agent.dispatch({"command": "list"})
    vault.unlock(MASTER)
    assert vault.get("legacy") == {"secret": "Original password", "enter": True,
                                   "comment": "Private account description åäö"}
    # Updating an existing password without a comment preserves its comment.
    vault.put("legacy", "Replacement password", True)
    assert vault.get("legacy")["comment"] == "Private account description åäö"
    agent.dispatch({"command": "put", "name": "legacy", "secret": None,
                    "enter": False, "comment": "Updated description"})
    assert vault.get("legacy") == {"secret": "Replacement password", "enter": False,
                                   "comment": "Updated description"}
    for invalid in (123, "x" * 4097, "line\nbreak", "\x1b[31m"):
        with pytest.raises(VaultError, match="Comment"):
            vault.set_comment("legacy", invalid)
    with pytest.raises(VaultError, match="No password"):
        vault.set_comment("missing", "Comment")
    def failed_save():
        raise OSError("disk full")
    with monkeypatch.context() as failure:
        failure.setattr(vault, "save", failed_save)
        with pytest.raises(OSError):
            vault.set_comment("legacy", "Must not survive failed save")
    assert vault.get("legacy")["comment"] == "Updated description"
    vault.set_comment("legacy", "")
    assert vault.get("legacy")["comment"] == ""


def test_cli_comment_prompts(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "rpc", lambda command, **fields: calls.append((command, fields)))
    answers = iter(["test password", "test comment", "replacement comment", ""])
    monkeypatch.setattr(cli, "hidden_prompt", lambda _: next(answers))
    cli.main(["put", "example", "--comment"])
    cli.main(["comment", "example"])
    cli.main(["comment", "example"])
    assert calls == [
        ("put", {"name": "example", "secret": "test password", "enter": False, "comment": "test comment"}),
        ("comment", {"name": "example", "comment": "replacement comment"}),
        ("comment", {"name": "example", "comment": ""}),
    ]
    assert capsys.readouterr().out == ""
