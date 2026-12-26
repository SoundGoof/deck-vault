"""Credential-scoped FIDO2 hmac-secret; no OTP slot or PIN configuration changes."""
import base64
from contextlib import contextmanager
import os

from fido2 import client as fido_client
from fido2.client import ClientError, Fido2Client, UserInteraction
from fido2.ctap import CtapError
from fido2.ctap2.extensions import HmacSecretExtension
from fido2.hid import CtapHidDevice
from fido2.server import Fido2Server
from fido2.webauthn import AttestedCredentialData

from .storage import VaultError

RP_ID = "deck-vault.localhost"
NO_PIN = "No FIDO2 PIN is configured on this key. Set one in YubiKey Manager, then add the key again."
DefaultClientDataCollector = getattr(fido_client, "DefaultClientDataCollector", None)
if DefaultClientDataCollector is None:
    # Python-FIDO2 1.2 (EL10) offers the same JSON option encoding as 2.x.
    from fido2.features import webauthn_json_mapping
    webauthn_json_mapping.enabled = True


def encode(value):
    return base64.b64encode(value).decode("ascii")


def decode(value):
    return base64.b64decode(value, validate=True)


class Interaction(UserInteraction):
    def __init__(self, pin):
        self.pin = pin
        self.submitted = False

    def request_pin(self, permissions, rp_id):
        # The library may retry after a bad PIN. Never submit the same PIN twice.
        if self.submitted:
            raise VaultError("The YubiKey rejected the PIN. Enter its existing FIDO2 PIN, not your vault master password; no automatic retries are made.")
        pin, self.pin = self.pin, None
        if not pin:
            raise VaultError("Enter your existing YubiKey FIDO2 PIN. This is not the vault master password or a new PIN.")
        self.submitted = True
        return pin

    def request_uv(self, permissions, rp_id):
        return False  # This UI explicitly offers PIN verification, not biometrics.


@contextmanager
def client(pin):
    devices = []
    try:
        devices = list(CtapHidDevice.list_devices())
        keys = [device for device in devices if device.descriptor.vid == 0x1050]
        if len(keys) != 1:
            raise VaultError("Connect exactly one accessible FIDO2 YubiKey and try again.")
        origin = "https://" + RP_ID
        collector = DefaultClientDataCollector(origin) if DefaultClientDataCollector else origin
        instance = Fido2Client(keys[0], collector,
                              user_interaction=Interaction(pin),
                              extensions=[HmacSecretExtension(allow_hmac_secret=True)])
        if "hmac-secret" not in instance.info.extensions:
            raise VaultError("This YubiKey does not support FIDO2 hmac-secret.")
        yield instance
    except (ClientError, CtapError) as error:
        cause = error.cause if isinstance(error, ClientError) else error
        code = getattr(cause, "code", None)
        name = getattr(code, "name", "")
        pin_errors = {
            "PIN_INVALID": "Incorrect YubiKey FIDO2 PIN. Enter the PIN already configured on this key, not your vault master password.",
            "PIN_AUTH_BLOCKED": "YubiKey PIN temporarily blocked. Unplug and reconnect the key before trying the correct PIN.",
            "PIN_BLOCKED": "YubiKey FIDO2 PIN is blocked. Unlock the vault with your master password.",
            "PIN_NOT_SET": NO_PIN,
        }
        if name in pin_errors:
            raise VaultError(pin_errors[name]) from None
        if "PIN" in name:
            raise VaultError("YubiKey PIN authentication failed (" + name + "). Enrollment did not complete.") from None
        if name in ("NO_CREDENTIALS", "INVALID_CREDENTIAL"):
            raise VaultError("This YubiKey is not enrolled for this vault.") from None
        if isinstance(error, ClientError) and error.code == ClientError.ERR.CONFIGURATION_UNSUPPORTED:
            # Raised before the key is asked for a touch, so this is never a timeout.
            raise VaultError("This YubiKey cannot verify you as configured. Check that a FIDO2 PIN is set on it (YubiKey Manager).") from None
        raise VaultError("YubiKey operation failed or timed out. Reconnect the enrolled key and touch it when flashing.") from None
    except OSError:
        raise VaultError("Cannot communicate with the YubiKey. Check its USB connection and permissions.") from None
    finally:
        for device in devices:
            device.close()


def server():
    return Fido2Server({"id": RP_ID, "name": "Deck Vault"}, attestation="none")


def assertion(instance, credential, salt, mode, event):
    if mode == "touch" and instance.info.options.get("alwaysUv"):
        raise VaultError("This YubiKey requires verification. Select PIN + touch instead.")
    verifier = server()
    options, state = verifier.authenticate_begin([credential], user_verification="required" if mode == "pin" else "discouraged")
    response = instance.get_assertion({**options["publicKey"], "timeout": 60000,
                                      "extensions": {"hmacGetSecret": {"salt1": salt}}}, event=event).get_response(0)
    if DefaultClientDataCollector:
        verifier.authenticate_complete(state, [credential], response)
        auth_data = response.response.authenticator_data
        extensions = response.client_extension_results
    else:
        verifier.authenticate_complete(state, [credential], response.credential_id,
                                       response.client_data, response.authenticator_data,
                                       response.signature)
        auth_data = response.authenticator_data
        extensions = response.extension_results
    # hmac-secret has separate outputs for verified and unverified assertions.
    if auth_data.is_user_verified() != (mode == "pin"):
        raise VaultError("YubiKey verification mode differs from the selected mode. Enroll again with the desired mode.")
    output = extensions.hmac_get_secret if extensions is not None else None
    if output is None or not isinstance(output.output1, bytes) or len(output.output1) != 32:
        raise VaultError("YubiKey did not return an encryption secret.")
    return output.output1


def enroll(pin, mode, event, progress=None):
    """Two touches: one creates the credential, one derives the secret.

    progress(step) is told which touch the key is waiting for, so the app can show it.
    """
    if mode not in ("touch", "pin"):
        raise VaultError("Choose touch or pin mode.")
    report = progress or (lambda step: None)
    with client(pin) as instance:
        # Creating the credential always verifies with the PIN, even for touch-only unlocking.
        if not instance.info.options.get("clientPin"):
            raise VaultError(NO_PIN)
        verifier = server()
        options, state = verifier.register_begin(
            {"id": os.urandom(32), "name": "Deck Vault"},
            resident_key_requirement="discouraged", user_verification="required",
            extensions={"hmacCreateSecret": True})
        report(1)
        response = instance.make_credential({**options["publicKey"], "timeout": 60000}, event=event)
        if DefaultClientDataCollector:
            auth = verifier.register_complete(state, response)
            extensions = response.client_extension_results
        else:
            auth = verifier.register_complete(state, response.client_data, response.attestation_object)
            extensions = response.extension_results
        if not extensions or not extensions.get("hmacCreateSecret"):
            raise VaultError("YubiKey did not enable hmac-secret for this credential.")
        credential = auth.credential_data
        salt = os.urandom(32)
        # New client prevents reuse of the registration's PIN token in touch mode.
    report(2)
    with client(pin if mode == "pin" else None) as instance:
        secret = assertion(instance, credential, salt, mode, event)
    return {"version": 1, "mode": mode, "credential": encode(bytes(credential)), "salt": encode(salt)}, secret


def unlock(metadata, pin, event):
    try:
        credential = AttestedCredentialData(decode(metadata["credential"]))
        salt = decode(metadata["salt"])
        mode = metadata["mode"]
        if metadata["version"] != 1 or mode not in ("touch", "pin") or len(salt) != 32:
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise VaultError("Damaged YubiKey enrollment. Unlock with the master password and enroll again.") from None
    with client(pin if mode == "pin" else None) as instance:
        return assertion(instance, credential, salt, mode, event)
