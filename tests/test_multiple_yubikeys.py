"""Multiple independent credentials, including staged master-key rotation."""
import base64
import copy
import json
import os

import pytest
from PySide6.QtWidgets import QDialog, QInputDialog, QLabel, QLineEdit

from deck_vault import cli, gui, storage
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError
from test_yubikey import Hardware, MASTER
from test_gui_regressions import editor

NEW = 'a different long test master password'


@pytest.fixture
def keys(tmp_path):
    vault = Vault(tmp_path / 'vault')
    vault.initialize(MASTER)
    vault.put('entry', 'test secret', comment='preserved comment')
    devices = [Hardware(), Hardware()]
    first = vault.enroll_yubikey(MASTER, 'first-pin', 'touch', devices[0], name='Daily')
    second = vault.enroll_yubikey(MASTER, 'second-pin', 'pin', devices[1], name='Backup')
    return vault, devices, [first, second]


def test_adding_restart_independent_unlock_edit_and_selected_removal(keys):
    vault, devices, registrations = keys
    record = json.loads(vault.path.read_text())
    assert record['version'] == 1 and [key['name'] for key in record['yubikeys']] == ['Daily', 'Backup']
    restarted = Vault(vault.path.parent)
    assert restarted.status()['yubikeys'] == registrations
    for hardware, key in zip(devices, registrations):
        restarted.unlock_yubikey('pin', hardware, key['id'])
        assert restarted.get('entry')['secret'] == 'test secret'
        restarted.put('another', 'another test secret')
        assert restarted.status()['yubikeys'] == registrations
    before = restarted.path.read_bytes()
    with pytest.raises(VaultError, match='Select a YubiKey'):
        restarted.remove_yubikey()
    assert restarted.path.read_bytes() == before
    restarted.remove_yubikey(registrations[0]['id'])
    assert restarted.status()['yubikeys'] == registrations[1:]
    with pytest.raises(VaultError, match='no longer exists'):
        restarted.unlock_yubikey(None, devices[0], registrations[0]['id'])
    restarted.unlock_yubikey('pin', devices[1])
    assert restarted.get('another')['secret'] == 'another test secret'
    restarted.unlock(MASTER)
    assert restarted.get('entry')


def test_selection_required_wrong_key_and_tampered_label_fail_closed(keys):
    vault, devices, registrations = keys
    for key_id, hardware in ((None, devices[0]), (registrations[0]['id'], devices[1])):
        with pytest.raises(VaultError):
            vault.unlock_yubikey(None, hardware, key_id)
        assert vault.status()['locked']
    record = json.loads(vault.path.read_text())
    record['yubikeys'][1]['name'] = 'Tampered name'
    vault.path.write_text(json.dumps(record))
    with pytest.raises(VaultError, match='decrypt'):
        vault.unlock_yubikey('pin', devices[1], registrations[1]['id'])
    vault.unlock(MASTER)  # Password recovery is independent of registration integrity.


def test_remove_and_add_and_failed_addition_preserve_other_key(keys, monkeypatch):
    vault, devices, registrations = keys
    original = copy.deepcopy(vault.yubikeys[0])
    replacement = Hardware()
    vault.remove_yubikey(registrations[1]['id'])
    added = vault.enroll_yubikey(MASTER, 'pin', 'touch', replacement, name='Backup')
    assert added['id'] != registrations[1]['id'] and added['mode'] == 'touch'
    assert vault.yubikeys[0] == original
    assert len(vault.yubikeys) == 2
    vault.unlock_yubikey(None, replacement, added['id'])
    with pytest.raises(VaultError, match='no longer exists'):
        vault.unlock_yubikey('pin', devices[1], registrations[1]['id'])
    vault.unlock(MASTER)
    before = vault.path.read_bytes()
    def fail():
        raise OSError('disk full')
    monkeypatch.setattr(vault, 'save', fail)
    with pytest.raises(OSError):
        vault.enroll_yubikey(MASTER, 'pin', 'touch', Hardware(), name='Third')
    assert len(vault.yubikeys) == 2
    with pytest.raises(OSError):
        vault.remove_yubikey(registrations[0]['id'])
    assert len(vault.yubikeys) == 2
    assert vault.path.read_bytes() == before


def test_duplicate_name_rejected_before_hardware(keys):
    vault, devices, _ = keys
    calls = len(devices[0].calls)
    with pytest.raises(VaultError, match='already has that name'):
        vault.enroll_yubikey(MASTER, 'pin', 'touch', devices[0], name='Daily')
    assert len(devices[0].calls) == calls


def test_staged_password_change_preserves_all_keys_and_data(keys):
    vault, devices, registrations = keys
    before_data = copy.deepcopy(vault.data)
    old_key, old_salt = vault.key, vault.salt
    before = vault.path.read_bytes()
    agent = Agent(vault)
    progress = agent.dispatch({'command': 'change-master-begin', 'password': MASTER, 'new_password': NEW})
    for number, (hardware, key) in enumerate(zip(devices, registrations), 1):
        assert progress['number'] == number and progress['key'] == key
        assert vault.path.read_bytes() == before
        agent.hardware = hardware
        progress = agent.dispatch({'command': 'change-master-next', 'key_id': key['id'], 'pin': f'pin-{number}'})
    assert progress == {'done': True}
    assert vault.status()['locked']
    with pytest.raises(VaultError, match='Wrong master'):
        vault.unlock(MASTER)
    vault.unlock(NEW)
    assert vault.key != old_key and vault.salt != old_salt
    assert vault.data == before_data
    for hardware, key in zip(devices, registrations):
        vault.unlock_yubikey('pin', hardware, key['id'])
        vault.verify_master(NEW)
        assert vault.data == before_data
        assert vault.status()['yubikeys'] == registrations
    raw = vault.path.read_bytes()
    for secret in [MASTER.encode(), NEW.encode(), old_key, vault.key, *devices[0].secrets.values(), *devices[1].secrets.values()]:
        assert secret not in raw
        assert base64.b64encode(secret) not in raw


@pytest.mark.parametrize('action', ['cancel', 'lock', 'expire', 'wrong-key', 'hardware-error', 'lock-in-hardware'])
def test_interrupted_password_change_never_writes_or_reopens(keys, action):
    vault, devices, registrations = keys
    before = vault.path.read_bytes()
    agent = Agent(vault)
    agent.hardware = devices[0]
    agent.dispatch({'command': 'change-master-begin', 'password': MASTER, 'new_password': NEW})
    agent.dispatch({'command': 'change-master-next', 'key_id': registrations[0]['id']})
    with pytest.raises(VaultError, match='Finish or cancel'):
        agent.dispatch({'command': 'yubikey-remove', 'password': MASTER, 'key_id': registrations[0]['id']})
    if action in ('cancel', 'lock'):
        agent.dispatch({'command': 'yubikey-cancel' if action == 'cancel' else 'lock'})
    elif action == 'expire':
        vault.clock = lambda: vault.last_used + 301
        assert vault.status()['locked']
    else:
        def hardware(*args, **kwargs):
            if action == 'hardware-error':
                raise VaultError('Disconnected')
            if action == 'lock-in-hardware':
                vault.lock()
            return os.urandom(32)
        agent.hardware = hardware
        with pytest.raises(VaultError):
            agent.dispatch({'command': 'change-master-next', 'key_id': registrations[1]['id']})
    assert vault.master_change is None
    assert vault.path.read_bytes() == before
    if action == 'expire':
        vault.clock = storage.now
    vault.unlock(MASTER)
    assert len(vault.status()['yubikeys']) == 2
    with pytest.raises(VaultError, match='Wrong master'):
        vault.unlock(NEW)


@pytest.mark.parametrize('after_replace', [False, True])
def test_multi_key_password_save_failure_keeps_all_keys_usable(keys, monkeypatch, after_replace):
    vault, devices, registrations = keys
    write = storage.atomic_write
    def fail(path, data):
        if after_replace:
            write(path, data)
        raise OSError('simulated fsync failure')
    vault.begin_change_master(MASTER, NEW)
    vault.continue_change_master(registrations[0]['id'], None, devices[0])
    monkeypatch.setattr(storage, 'atomic_write', fail)
    with pytest.raises(VaultError, match='Could not confirm'):
        vault.continue_change_master(registrations[1]['id'], 'pin', devices[1])
    assert vault.status()['locked']
    vault.unlock(NEW if after_replace else MASTER)
    for hardware, key in zip(devices, registrations):
        vault.unlock_yubikey('pin', hardware, key['id'])
        assert vault.get('entry')['secret'] == 'test secret'


def test_cli_lists_selects_adds_and_changes_master(keys, monkeypatch, capsys):
    vault, devices, registrations = keys
    agent = Agent(vault)
    agent.hardware = devices[0]
    def rpc(command, **fields):
        agent.last_unlock_attempt = -10
        return agent.dispatch({'command': command, **fields})
    monkeypatch.setattr(cli, 'rpc', rpc)
    cli.main(['yubikey-list'])
    assert 'Backup' in capsys.readouterr().out
    prompts = iter([MASTER, NEW, NEW, 'second-pin'])
    monkeypatch.setattr(cli, 'hidden_prompt', lambda _: next(prompts))
    def connect(prompt):
        agent.hardware = devices[1] if 'Backup' in prompt else devices[0]
        return ''
    monkeypatch.setattr('builtins.input', connect)
    cli.main(['change-master'])
    assert vault.status()['locked']
    assert NEW not in capsys.readouterr().out
    agent.hardware = devices[0]
    cli.main(['yubikey-unlock', '--key', registrations[0]['id']])
    vault.verify_master(NEW)
    monkeypatch.setattr(cli, 'hidden_prompt', lambda _: NEW)
    cli.main(['yubikey-remove', '--key', registrations[1]['id']])
    assert len(vault.yubikeys) == 1
    prompts = iter([NEW, 'new-pin'])
    monkeypatch.setattr(cli, 'hidden_prompt', lambda _: next(prompts))
    agent.hardware = Hardware()
    cli.main(['yubikey-enroll', '--name', 'New backup', '--mode', 'pin'])
    assert [item['name'] for item in vault.status()['yubikeys']] == ['Daily', 'New backup']


@pytest.mark.parametrize('cancel_after_first', [False, True])
def test_gui_add_select_pin_refresh_remove_and_rotate(editor, monkeypatch, cancel_after_first):
    window, vault, agent = editor.window, editor.vault, editor.agent
    password = 'temporary regression test master'
    devices = [Hardware(), Hardware()]
    monkeypatch.setattr(window, 'ask_enrollment_pin', lambda: 'test-pin')
    window.tabs.setCurrentIndex(2)
    for i, hardware in enumerate(devices):
        agent.hardware = hardware
        window.yubikey_name.setText(['Daily', 'Backup'][i])
        window.yubikey_mode.setCurrentIndex(i)
        window.enroll_master.setText(password)
        window.enroll_button.click()
        editor.settle()
        assert len(vault.yubikeys) == i + 1, window.note.text()
        assert window.enroll_button.text() == 'Add YubiKey' and not window.yubikey_name.text()
        assert window.registered_key.count() == i + 1 and window.remove_key_button.isEnabled()
    registrations = vault.status()['yubikeys']
    window.lock_button.click()
    editor.settle()
    window.unlock_key.setCurrentIndex(0)
    assert window.unlock_pin.isHidden()
    window.unlock_key.setCurrentIndex(1)
    assert not window.unlock_pin.isHidden()
    window.unlock_pin.setText('backup-pin')
    window.refresh()
    editor.settle()
    assert window.unlock_pin.text() == 'backup-pin'
    agent.hardware = devices[1]
    agent.last_unlock_attempt = -10
    window.yubikey_unlock_button.click()
    editor.settle()
    assert not vault.status()['locked'], window.note.text()
    assert devices[1].calls[-1][1]['pin'] == 'backup-pin'
    prompts = []
    def dialog_exec(dialog):
        fields = {field.accessibleName(): field for field in dialog.findChildren(QLineEdit)}
        if dialog.windowTitle() == 'Change master password':
            fields['Current password'].setText(password)
            fields['New password'].setText(NEW)
            fields['Confirm new password'].setText(NEW)
        else:
            agent.hardware = devices[len(prompts)]
            if 'YubiKey PIN' in fields:
                fields['YubiKey PIN'].setText('backup-pin')
            prompts.append(dialog.windowTitle())
            if cancel_after_first and len(prompts) == 2:
                return QDialog.DialogCode.Rejected
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(QDialog, 'exec', dialog_exec)
    agent.last_unlock_attempt = -10
    before = vault.path.read_bytes()
    window.change_master_password()
    editor.settle()
    assert len(prompts) == 2
    if cancel_after_first:
        assert vault.path.read_bytes() == before
        assert vault.master_change is None
        current_password = password
    else:
        assert vault.status()['locked'], window.note.text()
        current_password = NEW
    vault.unlock(current_password)
    assert vault.status()['yubikeys'] == registrations
    window.refresh()
    editor.settle()
    window.registered_key.setCurrentIndex(window.registered_key.findData(registrations[0]['id']))
    asked = []
    monkeypatch.setattr(window, 'confirm_action', lambda title, text: asked.append(text) or True)
    window.remove_key_button.click()
    editor.settle()
    assert vault.status()['yubikeys'] == registrations[1:]
    assert 'other registered keys' in asked[0]
    vault.lock()
    with pytest.raises(VaultError, match='locked'):
        vault.remove_yubikey(registrations[1]['id'])
    vault.unlock(current_password)
    assert vault.status()['yubikeys'] == registrations[1:]


def test_old_agent_cannot_receive_an_add_request(editor, monkeypatch):
    window = editor.window
    old_status = dict(window.state)
    del old_status['yubikeys']
    window.render(old_status)
    editor.settle()
    window.state = old_status
    window.enroll_master.setText('temporary regression test master')
    calls = []
    monkeypatch.setattr(window, 'ask_enrollment_pin', lambda: calls.append('PIN'))
    window.enroll_yubikey()
    assert not calls
    assert 'Restart' in window.note.text()
    monkeypatch.setattr(cli, 'rpc', lambda *args, **kwargs: old_status)
    monkeypatch.setattr(cli, 'hidden_prompt', lambda _: calls.append('password'))
    with pytest.raises(SystemExit):
        cli.main(['yubikey-enroll', '--name', 'Backup'])
    assert not calls


def test_generated_name_can_be_used_after_removal(tmp_path):
    vault = Vault(tmp_path / 'vault')
    vault.initialize(MASTER)
    first = vault.enroll_yubikey(MASTER, 'pin', 'touch', Hardware())
    second = vault.enroll_yubikey(MASTER, 'pin', 'touch', Hardware())
    vault.remove_yubikey(first['id'])
    third = vault.enroll_yubikey(MASTER, 'pin', 'touch', Hardware())
    assert third['name'] != second['name']
    assert len(vault.yubikeys) == 2


def test_touch_prompt_is_a_prominent_dialog_until_the_key_answers(editor):
    window, vault = editor.window, editor.vault
    hardware = Hardware()
    editor.agent.hardware = hardware
    vault.enroll_yubikey("temporary regression test master", "pin", "touch", hardware, name="Daily")
    window.lock_button.click()
    editor.settle()
    assert window.touch_dialog is None
    for cancel in (False, True):
        editor.agent.last_unlock_attempt = -10
        started, release = editor.hold("yubikey-unlock")
        window.yubikey_unlock_button.click()
        assert started.wait(5)
        dialog = window.touch_dialog
        assert dialog.isVisible() and dialog.isModal() and dialog.windowTitle() == "Touch your YubiKey"
        texts = [item.text() for item in dialog.findChildren(QLabel)]
        assert texts[0] == "Touch your YubiKey now" and "once to unlock" in texts[1]
        assert dialog.findChildren(QLabel)[0].font().pointSize() >= 20
        if cancel:
            dialog.reject()
            editor.wait(lambda: "yubikey-cancel" in editor.calls)
            assert "Cancelling" in window.note.text()
        else:
            assert "yubikey-cancel" not in editor.calls
        release.set()
        editor.settle()
        assert window.touch_dialog is None
        assert "yubikey-cancel" in editor.calls if cancel else not window.state["locked"]
        window.lock_button.click()
        editor.settle()


def test_enrollment_prompt_shows_first_touch_done_then_second(editor, monkeypatch):
    window, agent = editor.window, editor.agent
    agent.hardware = Hardware()
    monkeypatch.setattr(window, 'ask_enrollment_pin', lambda: 'test-pin')
    window.tabs.setCurrentIndex(2)
    window.yubikey_name.setText('Daily')
    window.enroll_master.setText('temporary regression test master')
    started, release = editor.hold('yubikey-enroll')
    window.enroll_button.click()
    assert started.wait(5)
    dialog = window.touch_dialog
    assert dialog.isVisible() and len(window.touch_steps) == 2
    first, second = window.touch_steps
    assert window.touch_heading.text() == 'Touch your YubiKey now'
    assert first.text() == '1  First touch: now' and first.font().bold() and first.isEnabled()
    assert second.text() == '2  Second touch' and not second.font().bold() and not second.isEnabled()
    agent.touch_step = 1
    editor.wait(lambda: editor.calls.count('status') >= 3)
    assert first.text() == '1  First touch: now'
    agent.touch_step = 2  # The agent saw the first touch.
    editor.wait(lambda: second.text() == '2  Second touch: now')
    assert first.text() == '✓  First touch done' and not first.font().bold()
    assert second.font().bold() and second.isEnabled()
    assert window.touch_heading.text() == 'Touch it once more'
    agent.touch_step = None
    release.set()
    editor.settle()
    assert window.touch_dialog is None and len(editor.vault.yubikeys) == 1
