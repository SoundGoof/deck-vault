import fcntl
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import resource
import select
import signal
import socket
import struct
import sys
import time
from threading import Event, Thread

from .storage import Vault, VaultError, private_dir, PASSWORD_SLOTS

LIMIT = 1024 * 1024  # Includes up to 200 history entries with Unicode names.


def data_dir():
    return Path(os.environ.get("DECK_VAULT_DATA_DIR",
                str(Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "deck-vault")))


def runtime_dir():
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base:
        raise VaultError("XDG_RUNTIME_DIR is missing. Run inside your desktop session.")
    return private_dir(Path(base) / "deck-vault")


def read_message(connection):
    data = bytearray()
    while len(data) <= LIMIT:
        chunk = connection.recv(min(4096, LIMIT + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in chunk:
            break
    if len(data) > LIMIT or not data.endswith(b"\n"):
        raise VaultError("Invalid request size or framing.")
    try:
        result = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise VaultError("Invalid request.") from None
    if not isinstance(result, dict):
        raise VaultError("Invalid request.")
    return result


def send_message(connection, value):
    data = json.dumps(value).encode() + b"\n"
    if len(data) > LIMIT:
        raise VaultError("Request or response is too large.")
    connection.sendall(data)


def rpc(command, **fields):
    path = runtime_dir() / "agent.sock"
    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(100)
    try:
        try:
            connection.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            # Nothing is started on demand: the key lives only while the app runs.
            raise VaultError("Deck Vault is not running. Open the app first.") from None
        send_message(connection, {"command": command, **fields})
        response = read_message(connection)
        if not response.get("ok"):
            raise VaultError(response.get("error", "Agent request failed."))
        return response["result"]
    finally:
        connection.close()


class Agent:
    def __init__(self, vault, keyboard=None, show_window=None):
        self.vault = vault
        self.keyboard = keyboard
        self.show_window = show_window
        self.last_unlock_attempt = -10.0
        self.server = None
        self.hardware_cancel = None
        self.touch_step = None  # Which touch an enrollment is waiting for; shown by the app.
        self.clock = time.monotonic
        self.typed = {}  # When typing of each password or token last ended.

    def refuse_repeat(self, kind, name):
        """Refuse to type what was typed a moment ago.

        Requests are handled one at a time, so presses made during typing wait in
        line. Without this, a bouncing or double-pressed key types the secret again.
        """
        block = self.vault.repeat_block()
        if block and self.clock() - self.typed.get((kind, name), -block) < block:
            self.vault.record_blocked(name, hotp=kind == "hotp")
            raise VaultError("Blocked: this was typed a moment ago. Nothing was typed.")

    def serial_input(self):
        from .serial_keyboard import SerialKeyboard
        self.vault.require_unlocked()
        return SerialKeyboard(port=self.vault.data.get("serial_port"))

    def serial_guard(self):
        # Serve lock/status requests during serial acknowledgement waits. Other
        # mutations must wait until typing finishes to avoid changing its target.
        if self.server and select.select([self.server], [], [], 0)[0]:
            connection, _ = self.server.accept()
            handle_connection(self, connection, busy=True)
        keyboard = self.input()
        keyboard.pump()
        self.vault.require_unlocked()

    def type_serial(self, entry, enter):
        self.serial_guard()
        if self.input().screen_locked():
            self.vault.lock()
            raise VaultError("Desktop is locked.")
        # ScreenSaver ActiveChanged events are pumped by every serial guard.
        self.serial_input().type_text(entry["secret"], enter, entry.get("serial_layout", "se"), self.serial_guard)

    def hardware(self, operation, **fields):
        from . import yubikey
        if self.keyboard and self.keyboard.screen_locked():
            self.vault.lock()
            raise VaultError("Unlock your desktop before using the YubiKey.")
        cancel = self.hardware_cancel = Event()
        if operation == "enroll":
            fields["progress"] = lambda step: setattr(self, "touch_step", step)
        generation = self.vault.lock_generation
        deadline = time.monotonic() + 85
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(getattr(yubikey, operation), event=cancel, **fields)
                while not future.done():
                    if self.keyboard:
                        self.keyboard.pump()
                    self.vault.expire()
                    if self.vault.lock_generation != generation or time.monotonic() >= deadline:
                        cancel.set()
                    # Keep lock/status/cancel responsive during a hardware touch prompt.
                    if self.server and select.select([self.server], [], [], 0)[0]:
                        connection, _ = self.server.accept()
                        handle_connection(self, connection, busy=True)
                    cancel.wait(0.05) if not cancel.is_set() else time.sleep(0.05)
                if cancel.is_set():
                    raise VaultError("YubiKey operation cancelled or timed out.")
                if self.keyboard and self.keyboard.screen_locked():
                    self.vault.lock()
                    raise VaultError("YubiKey operation cancelled because the desktop is locked.")
                return future.result()
        finally:
            cancel.set()
            self.hardware_cancel = None
            self.touch_step = None

    def input(self):
        if self.keyboard is None:
            from .portal import Keyboard
            try:
                self.keyboard = Keyboard(self.vault.lock, self.vault.require_unlocked)
            except Exception:
                raise VaultError("Cannot connect to the desktop. Run the app in your KDE or GNOME session.") from None
        return self.keyboard

    def dispatch(self, request):
        command = request.get("command")
        if self.keyboard:
            self.keyboard.pump()
        self.vault.expire()
        if command == "show":
            if self.show_window is None:
                raise VaultError("Deck Vault is running without a window.")
            self.show_window()
            return None
        if self.vault.master_change is not None and command not in (
                "status", "lock", "yubikey-cancel", "change-master-next"):
            raise VaultError("Finish or cancel the master password change first.")
        if command == "status":
            return {**self.vault.status(), "keyboard_ready": bool(self.keyboard and self.keyboard.ready),
                    "touch_step": self.touch_step,
                    "serial_port": (self.vault.data.get("serial_port") or os.environ.get("DECK_VAULT_SERIAL_PORT", "auto"))
                    if self.vault.data else None}
        if command == "lock":
            self.vault.lock()
            if self.hardware_cancel:
                self.hardware_cancel.set()
        elif command == "yubikey-cancel":
            self.vault.master_change = None
            if self.hardware_cancel:
                self.hardware_cancel.set()
        elif command == "yubikey-enroll":
            return self.vault.enroll_yubikey(request["password"], request.get("pin"), request.get("mode", "touch"),
                                     self.hardware, request.get("name"))
        elif command == "yubikey-remove":
            self.vault.remove_yubikey(request.get("key_id"))
        elif command in ("change-master", "change-master-begin"):
            if time.monotonic() - self.last_unlock_attempt < 1:
                raise VaultError("Wait a moment before trying again.")
            self.last_unlock_attempt = time.monotonic()
            if command == "change-master-begin":
                return self.vault.begin_change_master(request["password"], request["new_password"])
            self.vault.change_master(request["password"], request["new_password"], request.get("pin"), self.hardware)
        elif command == "change-master-next":
            return self.vault.continue_change_master(request.get("key_id"), request.get("pin"), self.hardware)
        elif command == "yubikey-unlock":
            if time.monotonic() - self.last_unlock_attempt < 1:
                raise VaultError("Wait a moment before trying again.")
            self.last_unlock_attempt = time.monotonic()
            self.vault.unlock_yubikey(request.get("pin"), self.hardware, request.get("key_id"))
        elif command in ("init", "unlock"):
            if time.monotonic() - self.last_unlock_attempt < 1:
                raise VaultError("Wait a moment before trying again.")
            self.last_unlock_attempt = time.monotonic()
            getattr(self.vault, "initialize" if command == "init" else "unlock")(request["password"])
        elif command == "list":
            return self.vault.entries()
        elif command == "get-secret":
            purpose = request.get("purpose")
            if purpose not in ("show", "copy"):
                raise VaultError("Choose show or copy for password access.")
            if self.keyboard and self.keyboard.screen_locked():
                self.vault.lock()
                raise VaultError("Desktop is locked.")
            entry = self.vault.get(request["name"])
            identifier = self.vault.begin_use(request["name"])
            # Record retrieval, not successful display/paste in another process.
            self.vault.finish_use(identifier, "retrieved-for-" + purpose)
            self.vault.touch()
            return entry["secret"]
        elif command == "buttons":
            return {"assignments": self.vault.buttons(), "names": [entry["name"] for entry in self.vault.entries()]}
        elif command == "buttons-set":
            self.vault.set_buttons(request["assignments"])
        elif command == "assign":
            slot = request["slot"]
            if type(slot) is not int or slot not in PASSWORD_SLOTS:
                raise VaultError("Choose button 1–5.")
            assignments = self.vault.buttons()
            assignments[str(slot)] = request.get("name")
            self.vault.set_buttons(assignments)
        elif command == "history":
            return self.vault.history(request.get("limit", 200))
        elif command == "hotp-list":
            return self.vault.hotp_tokens()
        elif command == "hotp-create":
            self.vault.create_hotp(request["name"], request.get("enter", False))
        elif command == "hotp-export":
            return self.vault.export_hotp(request["name"], request["password"])
        elif command == "hotp-resync":
            return self.vault.resync_hotp(request["name"])
        elif command == "hotp-settings":
            self.vault.set_hotp_enter(request["name"], request["enter"])
        elif command == "hotp-delete":
            self.vault.delete_hotp(request["name"], request["password"])
        elif command == "hotp-type":
            enter = request.get("enter")
            if enter is not None and type(enter) is not bool:
                raise VaultError("Enter must be true or false.")
            self.vault.hotp_token(request["name"])
            self.refuse_repeat("hotp", request["name"])
            keyboard = self.input()
            if not keyboard.ready:
                raise VaultError("Enable keyboard access in the app before typing HOTP codes.")
            if keyboard.screen_locked():
                self.vault.lock()
                raise VaultError("Desktop is locked.")
            code, default_enter, identifier = self.vault.reserve_hotp(request["name"])
            try:
                keyboard.type_text(code, default_enter if enter is None else enter)
            except Exception:
                self.vault.finish_use(identifier, "failed")
                raise VaultError("HOTP typing failed; the code may have been partially typed. The counter was advanced.") from None
            finally:
                code = None
                self.typed["hotp", request["name"]] = self.clock()
            self.vault.finish_use(identifier, "typed")
            self.vault.touch()
        elif command == "put":
            self.vault.put(request["name"], request["secret"], request.get("enter", False), request.get("comment"),
                           original_name=request.get("original_name"), create_only=request.get("create_only", False),
                           typing_backend=request.get("typing_backend"), serial_layout=request.get("serial_layout"))
        elif command == "comment":
            self.vault.set_comment(request["name"], request["comment"])
        elif command == "delete":
            self.vault.delete(request["name"])
        elif command == "timeout":
            self.vault.set_timeout(request["seconds"])
        elif command == "repeat-block":
            self.vault.set_repeat_block(request["seconds"])
        elif command == "disable-keyboard":
            if self.keyboard:
                self.keyboard.close()
        elif command == "prepare":
            self.vault.require_unlocked()
            self.input().prepare()
        elif command == "serial-port":
            self.vault.set_serial_port(request.get("port"))
        elif command == "serial-ports":
            from .serial_keyboard import serial_ports
            self.vault.require_unlocked()
            return {"ports": serial_ports(), "port": self.serial_input().port}
        elif command == "serial-probe":
            self.vault.require_unlocked()
            return self.serial_input().probe(self.serial_guard)
        elif command in ("type", "type-slot"):
            enter = request.get("enter")
            if enter is not None and type(enter) is not bool:
                raise VaultError("Enter must be true or false.")
            name = self.vault.button_name(request["slot"]) if command == "type-slot" else request["name"]
            entry = self.vault.get(name)
            self.refuse_repeat("password", name)
            identifier = self.vault.begin_use(name)
            try:
                effective_enter = entry["enter"] if enter is None else enter
                backend = entry.get("typing_backend", "desktop")
                if backend == "serial":
                    self.type_serial(entry, effective_enter)
                elif backend == "desktop":
                    self.input().type_text(entry["secret"], effective_enter)
                else:
                    raise VaultError("Unsupported keyboard type. Nothing was typed.")
            except Exception:
                self.vault.finish_use(identifier, "failed")
                raise
            finally:
                entry = None
                self.typed["password", name] = self.clock()
            self.vault.finish_use(identifier, "typed")
            self.vault.touch()
        else:
            raise VaultError("Unknown command.")
        return None


def handle_connection(agent, connection, busy=False):
    with connection:
        connection.settimeout(2)
        _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            return
        request = None
        try:
            request = read_message(connection)
            if busy and request.get("command") not in ("lock", "status", "yubikey-cancel", "show"):
                raise VaultError("An input or YubiKey operation is in progress. Finish or cancel it first.")
            result = agent.dispatch(request)
            response = {"ok": True, "result": result}
        except VaultError as error:
            response = {"ok": False, "error": str(error)}
        except Exception:
            response = {"ok": False, "error": "Operation failed. Check storage and desktop availability."}
        finally:
            request = None
        try:
            send_message(connection, response)
        except (OSError, VaultError):
            pass


def private_main_context():
    """Deliver this thread's D-Bus callbacks here, not on a GUI toolkit's main loop."""
    try:
        from gi.repository import GLib
    except (ImportError, ValueError):
        return None
    context = GLib.MainContext.new()
    context.push_thread_default()
    return context


def serve(stop=None, started=None, show_window=None):
    """Answer requests until stop is set. Returns False if another agent holds the lock.

    started(hosting) is called once: when the socket accepts requests, or when the
    lock turned out to be taken.
    """
    stop = stop or Event()
    started = started or (lambda hosting: None)
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    directory = runtime_dir()
    with (directory / "agent.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            started(False)
            return False
        context = private_main_context()
        agent = Agent(Vault(data_dir()), show_window=show_window)
        path = directory / "agent.sock"
        try:
            # Subscribe to desktop locking even before keyboard access is enabled.
            try:
                agent.input()
            except VaultError:
                pass
            path.unlink(missing_ok=True)
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(path))
                path.chmod(0o600)
                server.listen(8)
                server.settimeout(0.2)
                agent.server = server
                started(True)
                while not stop.is_set():
                    agent.vault.expire()
                    try:
                        if agent.keyboard:
                            agent.keyboard.pump()
                    except Exception:
                        # A broken desktop connection must not end the agent. Fail closed:
                        # lock, and drop the input session; lock monitoring stays subscribed.
                        agent.vault.lock()
                        try:
                            agent.keyboard.close()
                        except Exception:
                            pass
                    try:
                        connection, _ = server.accept()
                    except socket.timeout:
                        continue
                    try:
                        handle_connection(agent, connection)
                    except Exception:
                        continue  # One broken connection must not end the agent either.
        finally:
            agent.vault.lock()
            if agent.keyboard:
                agent.keyboard.close()
            path.unlink(missing_ok=True)
            if context is not None:
                context.pop_thread_default()
    return True


class HostedAgent:
    """Runs the agent on a thread of the app's own process.

    Quitting or crashing the app then takes the unlocked key and the keyboard
    permission with it, and a restarted app always runs its current code.
    """

    def __init__(self, show_window=None):
        self.stop = Event()
        self.ready = Event()
        self.hosting = False
        self.error = None
        self.thread = Thread(target=self.run, args=(show_window,), name="deck-vault-agent", daemon=True)

    def run(self, show_window):
        try:
            serve(self.stop, self.started, show_window)
        except Exception as error:
            self.error = error
        finally:
            self.hosting = False
            self.ready.set()

    def started(self, hosting):
        self.hosting = hosting
        self.ready.set()

    def start(self):
        """Returns True once requests are accepted, False if another agent is running."""
        self.thread.start()
        self.ready.wait()
        if self.error is not None:
            raise self.error
        return self.hosting

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(5)


def main():
    """Run the agent in the foreground without a window, for terminal-only use."""
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *unused: stop.set())
    try:
        if not serve(stop):
            print("deck-vault: Deck Vault is already running.", file=sys.stderr)
            raise SystemExit(1)
    except VaultError as error:
        print(f"deck-vault: {error}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
