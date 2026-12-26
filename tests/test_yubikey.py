import base64
import json
import os
import socket
from contextlib import contextmanager
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from deck_vault.service import Agent, read_message, send_message
from deck_vault.storage import Vault, VaultError
from deck_vault import yubikey
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fido2.cose import ES256
from fido2.ctap2.extensions import HMACGetSecretOutput
from fido2.utils import sha256
from fido2.webauthn import (AttestedCredentialData, AuthenticatorData, CollectedClientData,
                           AuthenticationResponse, AuthenticatorAssertionResponse,
                           AuthenticationExtensionsClientOutputs, AttestationObject,
                           AuthenticatorAttestationResponse, RegistrationResponse)

MASTER = "a long test master password"


class Hardware:
    def __init__(self):
        self.secrets = {mode: os.urandom(32) for mode in ("touch", "pin")}
        self.calls = []

    def __call__(self, operation, **fields):
        self.calls.append((operation, fields))
        if operation == "enroll":
            metadata = {"version": 1, "mode": fields["mode"], "credential": "test-credential",
                        "salt": base64.b64encode(os.urandom(32)).decode()}
            return metadata, self.secrets[fields["mode"]]
        return self.secrets[fields["metadata"]["mode"]]


@pytest.fixture
def vault(tmp_path):
    vault = Vault(tmp_path / "vault")
    vault.initialize(MASTER)
    vault.put("email", "a private saved password")
    return vault


@pytest.mark.parametrize("mode", ["touch", "pin"])
def test_enrollment_restart_unlock_recovery_and_removal(vault, mode):
    hardware = Hardware()
    vault.enroll_yubikey(MASTER, "setup-pin", mode, hardware)
    vault.set_timeout(0)
    raw = vault.path.read_bytes()
    for secret in (MASTER.encode(), b"setup-pin", vault.key, hardware.secrets[mode], b"a private saved password"):
        assert secret not in raw
    restarted = Vault(vault.path.parent)
    assert restarted.status()["yubikey_mode"] == mode
    restarted.unlock_yubikey(None if mode == "touch" else "setup-pin", hardware)
    assert restarted.status()["timeout"] == 0
    assert restarted.get("email")["secret"] == "a private saved password"
    event = restarted.begin_use("email")
    restarted.finish_use(event, "typed")
    restarted.lock()
    restarted.unlock(MASTER)
    assert restarted.history()[0]["result"] == "typed"
    restarted.put("second", "another secret")
    restarted.lock()
    restarted.unlock_yubikey(None, hardware)
    assert restarted.get("second")["secret"] == "another secret"
    restarted.remove_yubikey()
    assert restarted.status()["yubikey_mode"] is None
    restarted.lock()
    with pytest.raises(VaultError, match="No YubiKey"):
        restarted.unlock_yubikey(None, hardware)
    restarted.unlock(MASTER)
    assert restarted.get("email")


def test_wrong_key_and_tampered_mode_fail_closed(vault):
    hardware = Hardware()
    vault.enroll_yubikey(MASTER, "pin", "touch", hardware)
    vault.lock()
    with pytest.raises(VaultError, match="decrypt"):
        vault.unlock_yubikey(None, Hardware())
    assert vault.status()["locked"]
    record = json.loads(vault.path.read_text())
    record["yubikeys"][0]["mode"] = "pin"
    vault.path.write_text(json.dumps(record))
    with pytest.raises(VaultError, match="decrypt"):
        vault.unlock_yubikey("pin", hardware)
    assert vault.status()["locked"]
    vault.unlock(MASTER)  # Broken enrollment never removes master-password recovery.


def test_mode_changes_by_remove_and_add_and_metadata_is_authenticated(vault):
    hardware = Hardware()
    vault.enroll_yubikey(MASTER, "pin", "touch", hardware)
    vault.remove_yubikey()
    vault.enroll_yubikey(MASTER, "pin", "pin", hardware)
    assert len(vault.yubikeys) == 1
    vault.lock()
    vault.unlock_yubikey("pin", hardware)
    assert vault.status()["yubikey_mode"] == "pin"
    record = json.loads(vault.path.read_text())
    record["yubikeys"][0]["credential"] = "changed"
    vault.path.write_text(json.dumps(record))
    with pytest.raises(VaultError, match="decrypt"):
        vault.unlock_yubikey("pin", hardware)


def test_enrollment_requires_master_and_rolls_back_on_disk_failure(vault, monkeypatch):
    hardware = Hardware()
    with pytest.raises(VaultError, match="Wrong master"):
        vault.enroll_yubikey("incorrect", "pin", "touch", hardware)
    assert not hardware.calls
    vault.enroll_yubikey(MASTER, "pin", "touch", hardware)
    previous = vault.path.read_bytes()
    def failed_save():
        raise OSError("disk full")
    monkeypatch.setattr(vault, "save", failed_save)
    with pytest.raises(OSError):
        vault.enroll_yubikey(MASTER, "pin", "pin", Hardware(), name="Second")
    assert [key["mode"] for key in vault.yubikeys] == ["touch"]
    with pytest.raises(OSError):
        vault.remove_yubikey()
    assert [key["mode"] for key in vault.yubikeys] == ["touch"]
    assert vault.path.read_bytes() == previous


def test_lock_during_hardware_request_never_reopens_or_enrolls(vault):
    hardware = Hardware()
    vault.enroll_yubikey(MASTER, "pin", "touch", hardware)
    original = vault.path.read_bytes()
    def locking_hardware(operation, **fields):
        result = hardware(operation, **fields)
        vault.lock()
        return result
    with pytest.raises(VaultError, match="locked"):
        vault.enroll_yubikey(MASTER, "pin", "pin", locking_hardware)
    assert vault.status()["locked"]
    assert vault.path.read_bytes() == original
    with pytest.raises(VaultError, match="locked"):
        vault.unlock_yubikey(None, locking_hardware)
    assert vault.status()["locked"]


def test_pin_is_never_automatically_retried():
    interaction = yubikey.Interaction("entered-pin")
    assert interaction.request_pin(None, None) == "entered-pin"
    with pytest.raises(VaultError, match="no automatic retries"):
        interaction.request_pin(None, None)
    with pytest.raises(VaultError):
        yubikey.Interaction(None).request_pin(None, None)


@pytest.mark.parametrize("mode", ["touch", "pin"])
@pytest.mark.parametrize("bad_signature", [False, True])
def test_assertion_requires_valid_signature_and_selected_verification(mode, bad_signature):
    private = ec.generate_private_key(ec.SECP256R1())
    credential = AttestedCredentialData.create(bytes(16), os.urandom(32), ES256.from_cryptography_key(private.public_key()))
    secret, salt = os.urandom(32), os.urandom(32)
    event = Event()
    class Client:
        info = SimpleNamespace(options={})

        def get_assertion(self, options, **kwargs):
            assert kwargs["event"] is event
            assert options["userVerification"] == ("required" if mode == "pin" else "discouraged")
            assert options["extensions"] == {"hmacGetSecret": {"salt1": salt}}
            data = CollectedClientData.create("webauthn.get", options["challenge"], "https://" + yubikey.RP_ID)
            flags = AuthenticatorData.FLAG.UP | (AuthenticatorData.FLAG.UV if mode == "pin" else 0)
            auth = AuthenticatorData.create(sha256(yubikey.RP_ID.encode()), flags, 1)
            signature = private.sign(auth + data.hash, ec.ECDSA(hashes.SHA256()))
            if bad_signature:
                signature = bytes(len(signature))
            extensions = AuthenticationExtensionsClientOutputs({"hmacGetSecret": HMACGetSecretOutput(secret)})
            if yubikey.DefaultClientDataCollector:
                response = AuthenticationResponse(raw_id=credential.credential_id,
                    response=AuthenticatorAssertionResponse(client_data=data, authenticator_data=auth, signature=signature),
                    client_extension_results=extensions)
            else:
                response = AuthenticatorAssertionResponse(client_data=data, authenticator_data=auth,
                    signature=signature, credential_id=credential.credential_id, extension_results=extensions)
            return SimpleNamespace(get_response=lambda _: response)
    if bad_signature:
        with pytest.raises(ValueError):
            yubikey.assertion(Client(), credential, salt, mode, event)
    else:
        assert yubikey.assertion(Client(), credential, salt, mode, event) == secret


def test_touch_mode_rejects_always_verify_device():
    instance = SimpleNamespace(info=SimpleNamespace(options={"alwaysUv": True}))
    with pytest.raises(VaultError, match="PIN \\+ touch"):
        yubikey.assertion(instance, None, os.urandom(32), "touch", Event())


def test_registration_verifies_response_with_installed_fido_api(monkeypatch):
    private = ec.generate_private_key(ec.SECP256R1())
    credential = AttestedCredentialData.create(bytes(16), os.urandom(32), ES256.from_cryptography_key(private.public_key()))
    secret = os.urandom(32)
    pins = []
    class Client:
        info = SimpleNamespace(options={"clientPin": True})

        def make_credential(self, options, **kwargs):
            data = CollectedClientData.create("webauthn.create", options["challenge"], "https://" + yubikey.RP_ID)
            auth = AuthenticatorData.create(sha256(yubikey.RP_ID.encode()),
                AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV | AuthenticatorData.FLAG.AT, 0, credential)
            attestation = AttestationObject.create("none", auth, {})
            extensions = AuthenticationExtensionsClientOutputs({"hmacCreateSecret": True})
            if yubikey.DefaultClientDataCollector:
                return RegistrationResponse(raw_id=credential.credential_id,
                    response=AuthenticatorAttestationResponse(client_data=data, attestation_object=attestation),
                    client_extension_results=extensions)
            return AuthenticatorAttestationResponse(client_data=data, attestation_object=attestation,
                                                    extension_results=extensions)
    @contextmanager
    def client(pin):
        pins.append(pin)
        yield Client()
    def assertion(instance, registered, salt, mode, event):
        assert registered == credential and len(salt) == 32 and mode == "touch"
        return secret
    monkeypatch.setattr(yubikey, "client", client)
    monkeypatch.setattr(yubikey, "assertion", assertion)
    steps = []
    metadata, result = yubikey.enroll("test PIN", "touch", Event(), progress=lambda step: steps.append((step, len(pins))))
    assert result == secret and metadata["mode"] == "touch"
    assert yubikey.decode(metadata["credential"]) == credential
    assert pins == ["test PIN", None]
    # First touch is announced once the key is connected, the second before reconnecting.
    assert steps == [(1, 1), (2, 1)]
    assert yubikey.enroll("test PIN", "touch", Event())[1] == secret  # Reporting is optional.
    # A key without a PIN is refused with the real reason, before it is asked for a touch.
    for options in ({"clientPin": False}, {}):
        Client.info = SimpleNamespace(options=options)
        Client.make_credential = lambda *args, **kwargs: pytest.fail("The key must not be contacted")
        with pytest.raises(VaultError, match="No FIDO2 PIN is configured"):
            yubikey.enroll("anything", "touch", Event())


def test_unsupported_configuration_is_not_reported_as_a_timeout(monkeypatch):
    device = SimpleNamespace(descriptor=SimpleNamespace(vid=0x1050), close=lambda: None)
    monkeypatch.setattr(yubikey.CtapHidDevice, "list_devices", lambda: [device])
    def refuse(*args, **kwargs):
        raise yubikey.ClientError.ERR.CONFIGURATION_UNSUPPORTED("User verification not configured/supported")
    monkeypatch.setattr(yubikey, "Fido2Client", refuse)
    with pytest.raises(VaultError, match="FIDO2 PIN is set") as failure:
        with yubikey.client("pin"):
            pass
    assert "timed out" not in str(failure.value)


def test_status_reports_which_enrollment_touch_is_pending(vault, tmp_path, monkeypatch):
    waiting, proceed = Event(), Event()
    def two_touches(*, event, progress, **fields):
        for step in (1, 2):
            progress(step)
            waiting.set()
            assert proceed.wait(5)
            proceed.clear()
        return Hardware()("enroll", **fields)
    monkeypatch.setattr(yubikey, "enroll", two_touches)
    agent = Agent(vault)
    assert agent.dispatch({"command": "status"})["touch_step"] is None
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(tmp_path / "agent.sock"))
        listener.listen()
        agent.server = listener
        thread = Thread(target=agent.dispatch, args=({"command": "yubikey-enroll", "password": MASTER, "pin": "pin"},))
        thread.start()
        try:
            for expected in (1, 2):
                assert waiting.wait(5)
                waiting.clear()
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.settimeout(3)
                    connection.connect(str(tmp_path / "agent.sock"))
                    send_message(connection, {"command": "status"})
                    assert read_message(connection)["result"]["touch_step"] == expected
                proceed.set()
        finally:
            proceed.set()
            thread.join(5)
        assert not thread.is_alive()
    assert agent.dispatch({"command": "status"})["touch_step"] is None
    assert len(vault.yubikeys) == 1


@pytest.mark.parametrize("already_locked", [False, True])
def test_desktop_lock_prevents_hardware_unlock(vault, monkeypatch, already_locked):
    states = iter((True,) if already_locked else (False, True))
    keyboard = SimpleNamespace(screen_locked=lambda: next(states), pump=lambda: None)
    monkeypatch.setattr(yubikey, "unlock", lambda **fields: os.urandom(32))
    agent = Agent(vault, keyboard)
    with pytest.raises(VaultError, match="desktop"):
        agent.hardware("unlock", metadata={}, pin=None)
    assert vault.status()["locked"]


@pytest.mark.parametrize("command", ["lock", "yubikey-cancel"])
def test_agent_services_lock_and_cancel_while_waiting(vault, tmp_path, monkeypatch, command):
    started = Event()
    def waiting_operation(*, event, **fields):
        started.set()
        assert event.wait(5)
        raise VaultError("cancelled")
    monkeypatch.setattr(yubikey, "enroll", waiting_operation)
    agent = Agent(vault)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(tmp_path / "agent.sock"))
        listener.listen()
        agent.server = listener
        failures = []
        def enroll():
            try:
                agent.dispatch({"command": "yubikey-enroll", "password": MASTER, "pin": "pin"})
            except VaultError as error:
                failures.append(str(error))
        thread = Thread(target=enroll)
        thread.start()
        try:
            assert started.wait(5)
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(3)
                connection.connect(str(tmp_path / "agent.sock"))
                send_message(connection, {"command": command})
                assert read_message(connection)["ok"]
        finally:
            if agent.hardware_cancel:
                agent.hardware_cancel.set()
            thread.join(5)
        assert not thread.is_alive()
        assert failures
        assert vault.status()["yubikey_mode"] is None
        if command == "lock":
            assert vault.status()["locked"]
