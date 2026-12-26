import base64
import copy
import os

import pytest

from deck_vault import cli, storage
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError

OLD = 'original temporary master password'
NEW = 'replacement temporary master password'


@pytest.fixture
def vault(tmp_path):
    vault = Vault(tmp_path / 'vault')
    vault.initialize(OLD)
    vault.put('entry', 'temporary secret', True, 'comment', typing_backend='serial', serial_layout='us')
    vault.set_buttons({'1': 'entry', '2': None, '3': None, '4': None, '5': None})
    vault.create_hotp('token')
    vault.reserve_hotp('token')
    vault.finish_use(vault.begin_use('entry'), 'typed')
    vault.set_timeout(0)
    return vault


def enroll(vault, mode):
    secret = os.urandom(32)
    def hardware(operation, **fields):
        if operation == 'enroll':
            return {'version': 1, 'mode': mode, 'credential': 'test-only',
                    'salt': base64.b64encode(os.urandom(32)).decode()}, secret
        assert fields['pin'] == ('test-pin' if mode == 'pin' else None)
        return secret
    vault.enroll_yubikey(OLD, 'test-pin', mode, hardware)
    return hardware


@pytest.mark.parametrize('mode', [None, 'touch', 'pin'])
def test_change_preserves_everything_and_rejects_old_password(vault, mode):
    hardware = enroll(vault, mode) if mode else None
    before = copy.deepcopy(vault.data)
    old_salt, old_key = vault.salt, vault.key
    agent = Agent(vault)
    if hardware:
        agent.hardware = hardware
    agent.dispatch({'command': 'change-master', 'password': OLD, 'new_password': NEW,
                    'pin': 'test-pin' if mode == 'pin' else None})
    assert vault.status()['locked']
    restarted = Vault(vault.path.parent)
    with pytest.raises(VaultError, match='Wrong master'):
        restarted.unlock(OLD)
    restarted.unlock(NEW)
    assert restarted.data == before
    assert restarted.salt != old_salt and restarted.key != old_key
    assert restarted.status()['yubikey_mode'] == mode
    assert vault.path.stat().st_mode & 0o777 == 0o600
    for sensitive in (OLD, NEW, 'temporary secret'):
        assert sensitive.encode() not in vault.path.read_bytes()
    if hardware:
        restarted.unlock_yubikey('test-pin' if mode == 'pin' else None, hardware)
        assert restarted.data == before
        restarted.verify_master(NEW)


@pytest.mark.parametrize('password,new', [('wrong password', NEW), (OLD, 'short'), (OLD, OLD), (OLD, None), (OLD, 'a'*4097)])
def test_invalid_change_does_not_write(vault, password, new):
    before = vault.path.read_bytes()
    with pytest.raises(VaultError):
        vault.change_master(password, new)
    assert vault.path.read_bytes() == before
    vault.verify_master(OLD)


@pytest.mark.parametrize('failure', ['wrong-key', 'cancelled', 'locked'])
def test_hardware_failure_leaves_old_file(vault, failure):
    enroll(vault, 'touch')
    before = vault.path.read_bytes()
    def hardware(*args, **kwargs):
        if failure == 'cancelled':
            raise VaultError('Cancelled')
        if failure == 'locked':
            vault.lock()
        return os.urandom(32)
    with pytest.raises(VaultError):
        vault.change_master(OLD, NEW, hardware=hardware)
    assert vault.path.read_bytes() == before
    vault.unlock(OLD)


@pytest.mark.parametrize('after_replace', [False, True])
def test_write_failure_locks_and_file_remains_decryptable(vault, monkeypatch, after_replace):
    before = copy.deepcopy(vault.data)
    write = storage.atomic_write
    def fail(path, data):
        if after_replace:
            write(path, data)
        raise OSError('simulated write/fsync failure')
    monkeypatch.setattr(storage, 'atomic_write', fail)
    with pytest.raises(VaultError, match='Could not confirm'):
        vault.change_master(OLD, NEW)
    assert vault.status()['locked']
    vault.unlock(NEW if after_replace else OLD)
    assert vault.data == before


@pytest.mark.parametrize('match', [True, False])
def test_cli_hidden_prompts_and_confirmation(monkeypatch, capsys, match):
    prompts = iter([OLD, NEW, NEW if match else 'mismatch'])
    monkeypatch.setattr(cli, 'hidden_prompt', lambda _: next(prompts))
    calls = []
    def rpc(command, **fields):
        calls.append((command, fields))
        if command == 'status':
            return {'locked': False, 'yubikey_mode': None}
    monkeypatch.setattr(cli, 'rpc', rpc)
    if match:
        cli.main(['change-master'])
        assert calls[-1] == ('change-master', {'password': OLD, 'new_password': NEW})
    else:
        with pytest.raises(SystemExit):
            cli.main(['change-master'])
        assert len(calls) == 1
    output = capsys.readouterr()
    assert OLD not in output.out + output.err and NEW not in output.out + output.err
