import base64
import hmac
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unicodedata
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes
from .hotp import generate, MAX_COUNTER

AAD = b"deck-vault:v1"
PASSWORD_SLOTS = (1, 2, 3, 4, 5)
SERIAL_LAYOUTS = {"se": "Swedish", "us": "US English"}


class VaultError(Exception):
    pass


def now():
    # Includes suspended time, unlike monotonic on Linux.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if path.is_symlink() or not path.is_dir() or st.st_uid != os.getuid():
        raise VaultError("Unsafe application directory.")
    path.chmod(0o700)
    return path


def atomic_write(path, data):
    fd, temporary = tempfile.mkstemp(prefix=".vault-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_secret(secret):
    if not isinstance(secret, str) or not secret or len(secret) > 4096:
        raise VaultError("Password must contain 1–4096 characters.")
    if any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in secret):
        raise VaultError("Passwords cannot contain control characters or line breaks.")


def valid_timeout(seconds):
    return type(seconds) is int and (seconds == 0 or 30 <= seconds <= 86400)


REPEAT_BLOCK_DEFAULT = 2


def valid_repeat_block(seconds):
    return type(seconds) in (int, float) and 0 <= seconds <= 60


class Vault:
    def __init__(self, directory, clock=now):
        self.path = private_dir(directory) / "vault.json"
        self.clock = clock
        self.key = None
        self.salt = None
        self.data = None
        self.last_used = 0
        self.yubikeys = []
        self.master_change = None
        self.lock_generation = 0

    def lock(self):
        self.key = self.salt = self.data = None
        self.yubikeys = []
        self.master_change = None
        self.lock_generation += 1

    def expire(self):
        if self.key is not None and self.data["timeout"] != 0 and self.clock() - self.last_used >= self.data["timeout"]:
            self.lock()

    def require_unlocked(self):
        self.expire()
        if self.key is None:
            raise VaultError("Vault is locked. Unlock it in the app or with deck-vault unlock.")

    def touch(self):
        self.last_used = self.clock()

    @staticmethod
    def derive(password, salt):
        if not isinstance(password, str) or not password or len(password) > 4096:
            raise VaultError("Enter a master password (maximum 4096 characters).")
        return Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password.encode())

    def initialize(self, password):
        if self.path.exists():
            raise VaultError("A vault already exists.")
        if len(password) < 12:
            raise VaultError("Use a master password of at least 12 characters.")
        self.salt = os.urandom(16)
        self.key = self.derive(password, self.salt)
        self.data = {"entries": {}, "timeout": 300, "history": []}
        self.touch()
        try:
            self.save()
        except Exception:
            self.lock()
            raise

    def unlock(self, password):
        self.lock()
        if not self.path.exists():
            raise VaultError("Create a vault first.")
        try:
            record = json.loads(self.path.read_text())
            if record["version"] != 1:
                raise ValueError()
            salt = base64.b64decode(record["salt"], validate=True)
            nonce = base64.b64decode(record["nonce"], validate=True)
            ciphertext = base64.b64decode(record["ciphertext"], validate=True)
            if len(salt) != 16 or len(nonce) != 12:
                raise ValueError()
            key = self.derive(password, salt)
            data = json.loads(AESGCM(key).decrypt(nonce, ciphertext, AAD))
            if not isinstance(data["entries"], dict) or not valid_timeout(data["timeout"]):
                raise ValueError()
            keys = self.record_yubikeys(record)
        except (InvalidTag, ValueError, KeyError, TypeError):
            raise VaultError("Wrong master password or damaged vault.") from None
        self.key, self.salt, self.data = key, salt, data
        self.yubikeys = keys
        self.touch()

    def verify_master(self, password):
        self.require_unlocked()
        if not hmac.compare_digest(self.derive(password, self.salt), self.key):
            raise VaultError("Wrong master password.")

    @staticmethod
    def record_yubikeys(record):
        keys = record.get("yubikeys", [])
        if not isinstance(keys, list):
            raise ValueError("Invalid YubiKey registrations")
        return keys

    @staticmethod
    def key_info(metadata):
        return {"id": metadata["id"], "name": metadata["name"], "mode": metadata["mode"]}

    @classmethod
    def select_yubikey(cls, keys, key_id=None):
        if not keys:
            raise VaultError("No YubiKey is enrolled. Unlock with the master password to enroll one.")
        if key_id is None and len(keys) == 1:
            return keys[0]
        if key_id is None:
            raise VaultError("Select a YubiKey from the registered keys first.")
        for metadata in keys:
            if cls.key_info(metadata)["id"] == key_id:
                return metadata
        raise VaultError("That YubiKey registration no longer exists. Refresh and select a key.")

    def master_change_progress(self):
        pending = self.master_change
        if pending is None:
            return {"done": True}
        return {"done": False, "key": self.key_info(pending["registrations"][pending["index"]]),
                "number": pending["index"] + 1, "total": len(pending["registrations"])}

    def begin_change_master(self, password, new_password):
        self.verify_master(password)
        if not isinstance(new_password, str) or not 12 <= len(new_password) <= 4096:
            raise VaultError("Use a new master password of 12–4096 characters.")
        if new_password == password:
            raise VaultError("Choose a different master password.")
        if self.master_change is not None:
            raise VaultError("A master password change is already in progress. Cancel it first.")
        salt = os.urandom(16)
        self.master_change = {"key": self.derive(new_password, salt), "salt": salt,
                              "registrations": [metadata.copy() for metadata in self.yubikeys],
                              "index": 0, "generation": self.lock_generation}
        self.touch()
        if not self.yubikeys:
            self.finish_change_master()
        return self.master_change_progress()

    def continue_change_master(self, key_id, pin, hardware):
        self.require_unlocked()
        pending = self.master_change
        if pending is None:
            raise VaultError("Start a master password change first.")
        metadata = pending["registrations"][pending["index"]]
        if self.key_info(metadata)["id"] != key_id:
            raise VaultError("Connect the requested YubiKey for this password change.")
        try:
            secret = hardware("unlock", metadata=metadata, pin=pin)
            self.require_unlocked()
            if self.master_change is not pending or pending["generation"] != self.lock_generation:
                raise VaultError("Vault was locked or password change cancelled. Nothing changed.")
            try:
                wrapped_key = AESGCM(self.wrapping_key(secret, self.salt)).decrypt(
                    base64.b64decode(metadata["nonce"], validate=True),
                    base64.b64decode(metadata["wrapped_key"], validate=True),
                    self.wrapping_aad(metadata, self.salt))
                if not hmac.compare_digest(wrapped_key, self.key):
                    raise ValueError()
            except (InvalidTag, ValueError, KeyError, TypeError):
                raise VaultError("YubiKey verification failed. Master password unchanged.") from None
            self.wrap_yubikey(metadata, secret, pending["key"], pending["salt"])
            pending["index"] += 1
            self.touch()
            if pending["index"] == len(pending["registrations"]):
                self.finish_change_master()
        except Exception:
            self.master_change = None
            raise
        return self.master_change_progress()

    def finish_change_master(self):
        self.require_unlocked()
        pending = self.master_change
        if pending is None or pending["index"] != len(pending["registrations"]):
            raise VaultError("Verify every registered YubiKey before saving.")
        self.key, self.salt, self.yubikeys = pending["key"], pending["salt"], pending["registrations"]
        try:
            self.save()
        except Exception:
            # A directory-fsync failure can occur after atomic replacement.
            raise VaultError("Could not confirm the password change. Vault locked. Try the current password, then the new one if needed.") from None
        finally:
            self.lock()

    def change_master(self, password, new_password, pin=None, hardware=None):
        # Single-request compatibility; GUI/CLI use the staged flow for multiple keys.
        self.require_unlocked()
        if len(self.yubikeys) > 1:
            raise VaultError("Use the guided password change to verify each registered YubiKey.")
        if self.yubikeys and hardware is None:
            raise VaultError("Connect the enrolled YubiKey to preserve YubiKey unlocking.")
        progress = self.begin_change_master(password, new_password)
        if not progress["done"]:
            self.continue_change_master(progress["key"]["id"], pin, hardware)

    @staticmethod
    def wrapping_key(secret, salt):
        if not isinstance(secret, bytes) or len(secret) != 32:
            raise VaultError("Invalid YubiKey encryption secret.")
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
                    info=b"deck-vault:yubikey-wrap:v1").derive(secret)

    @staticmethod
    def wrapping_aad(metadata, salt):
        fields = {key: metadata[key] for key in ("version", "mode", "credential", "salt", "id", "name")}
        return b"deck-vault:yubikey:v1:" + salt + json.dumps(fields, sort_keys=True).encode()

    def wrap_yubikey(self, metadata, secret, key, salt):
        nonce = os.urandom(12)
        wrapped = AESGCM(self.wrapping_key(secret, salt)).encrypt(nonce, key, self.wrapping_aad(metadata, salt))
        metadata.update(nonce=base64.b64encode(nonce).decode(), wrapped_key=base64.b64encode(wrapped).decode())

    def enroll_yubikey(self, password, pin, mode, hardware, name=None):
        """Add a registration. To change a key's mode, remove it and add it again."""
        self.verify_master(password)
        if mode not in ("touch", "pin"):
            raise VaultError("Choose touch or pin mode.")
        names = {self.key_info(item)["name"] for item in self.yubikeys}
        if name is None:
            number = 1
            while f"YubiKey {number}" in names:
                number += 1
            name = f"YubiKey {number}"
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or any(unicodedata.category(c).startswith("C") for c in name):
            raise VaultError("Enter a YubiKey name of 1–80 characters without control characters.")
        name = name.strip()
        if name in names:
            raise VaultError("A YubiKey already has that name. Choose a different name.")
        generation = self.lock_generation
        metadata, secret = hardware("enroll", pin=pin, mode=mode)
        self.require_unlocked()
        if generation != self.lock_generation:
            raise VaultError("Vault was locked during YubiKey enrollment. Try again.")
        metadata = {**metadata, "id": uuid.uuid4().hex, "name": name}
        self.wrap_yubikey(metadata, secret, self.key, self.salt)
        previous = self.yubikeys
        self.yubikeys = [*previous, metadata]
        try:
            self.save()
        except Exception:
            self.yubikeys = previous
            raise
        self.touch()
        return self.key_info(metadata)

    def remove_yubikey(self, key_id=None):
        """Dropping an unlock method needs an unlocked vault, not the master password."""
        self.require_unlocked()
        selected = self.select_yubikey(self.yubikeys, key_id)
        previous = self.yubikeys
        self.yubikeys = [item for item in previous if item is not selected]
        try:
            self.save()
        except Exception:
            self.yubikeys = previous
            raise
        self.touch()

    def unlock_yubikey(self, pin, hardware, key_id=None):
        self.lock()
        generation = self.lock_generation
        if not self.path.exists():
            raise VaultError("Create a vault first.")
        try:
            record = json.loads(self.path.read_text())
            keys = self.record_yubikeys(record)
            metadata = self.select_yubikey(keys, key_id)
            salt = base64.b64decode(record["salt"], validate=True)
            if record["version"] != 1 or len(salt) != 16:
                raise ValueError()
            secret = hardware("unlock", metadata=metadata, pin=pin)
            if generation != self.lock_generation:
                raise VaultError("YubiKey unlock cancelled because the vault was locked.")
            key = AESGCM(self.wrapping_key(secret, salt)).decrypt(
                base64.b64decode(metadata["nonce"], validate=True),
                base64.b64decode(metadata["wrapped_key"], validate=True), self.wrapping_aad(metadata, salt))
            data = json.loads(AESGCM(key).decrypt(base64.b64decode(record["nonce"], validate=True),
                                                base64.b64decode(record["ciphertext"], validate=True), AAD))
            if not isinstance(data["entries"], dict) or not valid_timeout(data["timeout"]):
                raise ValueError()
        except (InvalidTag, ValueError, KeyError, TypeError):
            raise VaultError("YubiKey could not decrypt this vault. Use the master password and enroll again.") from None
        self.key, self.salt, self.data, self.yubikeys = key, salt, data, keys
        self.touch()

    def save(self):
        nonce = os.urandom(12)
        ciphertext = AESGCM(self.key).encrypt(nonce, json.dumps(self.data).encode(), AAD)
        record = {"version": 1, "salt": base64.b64encode(self.salt).decode(),
                  "nonce": base64.b64encode(nonce).decode(),
                  "ciphertext": base64.b64encode(ciphertext).decode()}
        if self.yubikeys:
            record["yubikeys"] = self.yubikeys
        atomic_write(self.path, json.dumps(record).encode())

    def status(self):
        self.expire()
        keys = []
        if self.path.exists():
            try:
                keys = [self.key_info(item) for item in self.record_yubikeys(json.loads(self.path.read_text()))
                        if isinstance(item, dict) and item.get("mode") in ("touch", "pin")]
            except (ValueError, OSError, AttributeError, KeyError, TypeError):
                pass  # Master-password recovery remains available for damaged metadata.
        return {"initialized": self.path.exists(), "locked": self.key is None,
                "serial_port": self.data.get("serial_port") if self.data else None,
                "timeout": self.data["timeout"] if self.data else None,
                "repeat_block": self.repeat_block() if self.data else None,
                "yubikey_mode": keys[0]["mode"] if keys else None, "yubikeys": keys}

    def entries(self):
        self.require_unlocked()
        return [{"name": k, "enter": v["enter"], "comment": v.get("comment", ""),
                 **({"typing_backend": v["typing_backend"]} if "typing_backend" in v else {}),
                 **({"serial_layout": v["serial_layout"]} if "serial_layout" in v else {})}
                for k, v in sorted(self.data["entries"].items())]

    def buttons(self):
        self.require_unlocked()
        defaults = {str(i): None for i in PASSWORD_SLOTS}
        return defaults | self.data.get("buttons", {})

    def set_buttons(self, assignments):
        self.require_unlocked()
        if not isinstance(assignments, dict) or set(assignments) != {str(i) for i in PASSWORD_SLOTS}:
            raise VaultError("Provide assignments for buttons 1–5.")
        for name in assignments.values():
            if name is not None:
                if not isinstance(name, str):
                    raise VaultError("Choose a saved password or leave the button unassigned.")
                self.get(name)
        previous = self.data.get("buttons")
        self.data["buttons"] = assignments.copy()
        try:
            self.save()
        except Exception:
            self.restore_buttons(previous)
            raise
        self.touch()

    def restore_buttons(self, previous):
        if previous is None:
            self.data.pop("buttons", None)
        else:
            self.data["buttons"] = previous

    def button_name(self, slot):
        if type(slot) is not int or slot not in PASSWORD_SLOTS:
            raise VaultError("Choose button 1–5.")
        name = self.buttons()[str(slot)]
        if name is None:
            raise VaultError(f"Pass {slot} is unassigned. Choose a password in the Buttons tab.")
        self.get(name)
        return name

    def put(self, name, secret, enter=False, comment=None, original_name=None, create_only=False, typing_backend=None, serial_layout=None):
        self.require_unlocked()
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable():
            raise VaultError("Give the password a printable name of 1–100 characters.")
        if type(create_only) is not bool:
            raise VaultError("Create-only must be true or false.")
        if create_only and original_name is not None:
            raise VaultError("A new password cannot rename an existing entry.")
        if create_only and name in self.data["entries"]:
            raise VaultError("A password with that name already exists. Choose a different name.")
        source_name = name if original_name is None else original_name
        if original_name is not None:
            self.get(original_name)
            if name != original_name and name in self.data["entries"]:
                raise VaultError("A password with that name already exists. Choose a different name.")
        if secret is None:
            secret = self.get(source_name)["secret"]
        validate_secret(secret)
        if type(enter) is not bool:
            raise VaultError("Enter must be true or false.")
        if comment is None:
            comment = self.data["entries"].get(source_name, {}).get("comment", "")
        if not isinstance(comment, str) or len(comment) > 4096 or (comment and not comment.isprintable()):
            raise VaultError("Comment must contain at most 4096 printable characters.")
        if typing_backend is None:
            typing_backend = self.data["entries"].get(source_name, {}).get("typing_backend", "desktop")
        if typing_backend not in ("desktop", "serial"):
            raise VaultError("Choose the desktop keyboard or USB serial keyboard.")
        if serial_layout is None:
            serial_layout = self.data["entries"].get(source_name, {}).get("serial_layout", "se")
        if not isinstance(serial_layout, str) or serial_layout not in SERIAL_LAYOUTS:
            raise VaultError("Choose a supported USB keyboard layout.")
        previous = self.data["entries"].copy()
        previous_buttons = self.data.get("buttons")
        if original_name is not None and original_name != name:
            self.data["buttons"] = {slot: name if target == original_name else target
                                    for slot, target in self.buttons().items()}
            del self.data["entries"][original_name]
        self.data["entries"][name] = {"secret": secret, "enter": enter, "comment": comment}
        if typing_backend != "desktop":
            self.data["entries"][name]["typing_backend"] = typing_backend
        if serial_layout != "se":
            self.data["entries"][name]["serial_layout"] = serial_layout
        try:
            self.save()
        except Exception:
            self.data["entries"] = previous
            self.restore_buttons(previous_buttons)
            raise
        self.touch()

    def set_comment(self, name, comment):
        entry = self.get(name)
        self.put(name, None, entry["enter"], comment)

    def get(self, name):
        self.require_unlocked()
        if name not in self.data["entries"]:
            raise VaultError("No password saved with that name.")
        return self.data["entries"][name].copy()

    def delete(self, name):
        self.get(name)
        previous_buttons = self.data.get("buttons")
        self.data["buttons"] = {slot: None if target == name else target
                                for slot, target in self.buttons().items()}
        entry = self.data["entries"].pop(name)
        try:
            self.save()
        except Exception:
            self.data["entries"][name] = entry
            self.restore_buttons(previous_buttons)
            raise
        self.touch()

    def set_serial_port(self, port):
        self.require_unlocked()
        if not isinstance(port, str) or (port != "auto" and (
                not port.startswith("/dev/") or not port.isprintable() or len(port) > 4096
                or ".." in port.split("/"))):
            raise VaultError("USB keyboard port must be auto or an absolute path under /dev/.")
        old = self.data.get("serial_port")
        self.data["serial_port"] = port
        try:
            self.save()
        except Exception:
            if old is None:
                self.data.pop("serial_port", None)
            else:
                self.data["serial_port"] = old
            raise
        self.touch()

    def set_timeout(self, seconds):
        self.require_unlocked()
        if not valid_timeout(seconds):
            raise VaultError("Idle auto-lock must be 0 (disabled) or between 30 and 86400 seconds.")
        old = self.data["timeout"]
        self.data["timeout"] = seconds
        try:
            self.save()
        except Exception:
            self.data["timeout"] = old
            raise
        self.touch()

    def repeat_block(self):
        """Seconds after typing during which the same password or token is not typed again."""
        seconds = self.data.get("repeat_block", REPEAT_BLOCK_DEFAULT) if self.data else REPEAT_BLOCK_DEFAULT
        return seconds if valid_repeat_block(seconds) else REPEAT_BLOCK_DEFAULT

    def set_repeat_block(self, seconds):
        self.require_unlocked()
        if not valid_repeat_block(seconds):
            raise VaultError("The repeat block must be between 0 (off) and 60 seconds.")
        old = self.data.get("repeat_block")
        self.data["repeat_block"] = seconds
        try:
            self.save()
        except Exception:
            if old is None:
                del self.data["repeat_block"]
            else:
                self.data["repeat_block"] = old
            raise
        self.touch()

    def hotp_tokens(self):
        self.require_unlocked()
        return [{"name": name, "serial": token["serial"], "counter": token["counter"],
                 "enter": token["enter"]} for name, token in sorted(self.data.get("hotp", {}).items())]

    def create_hotp(self, name, enter=False):
        self.require_unlocked()
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable():
            raise VaultError("Give the token a printable name of 1–100 characters.")
        if type(enter) is not bool:
            raise VaultError("Enter must be true or false.")
        tokens = self.data.setdefault("hotp", {})
        if name in tokens:
            raise VaultError("A token with this name already exists. It was not replaced.")
        tokens[name] = {"secret": os.urandom(20).hex(), "serial": "DV" + uuid.uuid4().hex,
                        "counter": 0, "enter": enter}
        try:
            self.save()
        except Exception:
            self.lock()  # A failed fsync can happen after the replacement committed.
            raise
        self.touch()

    def hotp_token(self, name):
        self.require_unlocked()
        if name not in self.data.get("hotp", {}):
            raise VaultError("No HOTP token saved with that name.")
        return self.data["hotp"][name]

    def export_hotp(self, name, password):
        self.verify_master(password)
        token = self.hotp_token(name)
        self.touch()
        return f"{token['serial']},{token['secret']},{token['counter']}"

    def set_hotp_enter(self, name, enter):
        token = self.hotp_token(name)
        if type(enter) is not bool:
            raise VaultError("Enter must be true or false.")
        token["enter"] = enter
        try:
            self.save()
        except Exception:
            self.lock()
            raise
        self.touch()

    def delete_hotp(self, name, password):
        self.verify_master(password)
        self.hotp_token(name)
        del self.data["hotp"][name]
        try:
            self.save()
        except Exception:
            self.lock()
            raise
        self.touch()

    def reserve_hotp(self, name):
        """Commit the counter and audit event together before releasing a code."""
        codes, enter, identifier = self._reserve_hotp(name, 1, "requested")
        return codes[0], enter, identifier

    def resync_hotp(self, name):
        codes, _, _ = self._reserve_hotp(name, 3, "resync")
        return codes

    def _reserve_hotp(self, name, count, outcome):
        token = self.hotp_token(name)
        counter = token["counter"]
        if type(counter) is not int or not 0 <= counter <= MAX_COUNTER - count + 1:
            raise VaultError("HOTP counter is exhausted or invalid. Create a new token.")
        codes = [generate(bytes.fromhex(token["secret"]), counter + offset) for offset in range(count)]
        identifier = uuid.uuid4().hex
        event = {"id": identifier, "name": name, "kind": "hotp", "counter": counter, "count": count,
                 "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"), "result": outcome}
        token["counter"] += count
        self.data.setdefault("history", []).append(event)
        enter = token["enter"]
        try:
            self.save()
        except Exception:
            self.lock()
            raise VaultError("Could not save the HOTP counter. Nothing was typed; unlock the vault before retrying.") from None
        self.touch()
        return codes, enter, identifier

    def begin_use(self, name):
        """Persist retrieval before typing so crashes cannot hide the attempt."""
        self.require_unlocked()
        event = {"id": uuid.uuid4().hex, "name": name,
                 "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "result": "requested"}
        history = self.data.setdefault("history", [])
        history.append(event)
        try:
            self.save()
        except Exception:
            history.pop()
            raise VaultError("Could not record password access. Nothing was typed.") from None
        return event["id"]

    def record_blocked(self, name, hotp=False):
        """Note in the usage log that a repeated request was refused; nothing was retrieved."""
        self.require_unlocked()
        event = {"id": uuid.uuid4().hex, "name": name,
                 "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"), "result": "blocked"}
        if hotp:
            event["kind"] = "hotp"
        history = self.data.setdefault("history", [])
        history.append(event)
        try:
            self.save()
        except Exception:
            history.pop()  # The request is refused either way.

    def finish_use(self, identifier, outcome):
        # A desktop lock may have cleared the key mid-request. The persisted
        # 'requested' record then correctly leaves the outcome unknown.
        if self.data is None:
            return
        event = next(event for event in self.data["history"] if event["id"] == identifier)
        previous = event["result"]
        event["result"] = outcome
        try:
            self.save()
        except Exception:
            event["result"] = previous
            raise VaultError("Password access was recorded, but its completion could not be saved.") from None

    def history(self, limit=200):
        self.require_unlocked()
        if type(limit) is not int or not 1 <= limit <= 200:
            raise VaultError("History limit must be between 1 and 200.")
        return [event.copy() for event in reversed(self.data.get("history", [])[-limit:])]
