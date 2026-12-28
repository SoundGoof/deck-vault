import argparse
import getpass
import json
import os
import resource
import shutil
import subprocess
import sys

from .paths import version
from .service import rpc
from .storage import Vault, VaultError, PASSWORD_SLOTS, SERIAL_LAYOUTS


def parser():
    result = argparse.ArgumentParser(description="Encrypted local password vault for OpenDeck")
    result.add_argument("--version", action="version", version=f"deck-vault {version()}")
    commands = result.add_subparsers(dest="command")
    for command, help_text in (
        ("gui", "Open the vault window"), ("agent", "Run without a window, for terminal-only use"),
        ("init", "Create a vault"),
        ("unlock", "Unlock with your master password"), ("lock", "Lock immediately"),
        ("status", "Show lock and keyboard status"), ("list", "List names and comments, never passwords"),
        ("prepare", "Request desktop keyboard permission"),
        ("disable-keyboard", "Disconnect desktop keyboard access")):
        commands.add_parser(command, help=help_text)
    commands.add_parser("serial-probe", help="Check the CH9329 USB keyboard without typing")
    commands.add_parser("serial-ports", help="List USB serial ports without opening them")
    serial_port = commands.add_parser("serial-port", help="Save the USB keyboard port for all USB entries")
    serial_port.add_argument("port", help="Device path under /dev/, or auto for autodetection")
    commands.add_parser("change-master", help="Change the master password of an unlocked vault using hidden prompts")
    enroll = commands.add_parser("yubikey-enroll", help="Add a YubiKey; existing keys keep working")
    enroll.add_argument("--name", help="Label for this key, visible while locked")
    commands.add_parser("yubikey-list", help="List registered key IDs, names and unlock modes")
    enroll.add_argument("--mode", choices=("touch", "pin"), default="touch", help="Unlock with touch only (default), or PIN + touch")
    for command, help_text in (("yubikey-unlock", "Unlock with a selected YubiKey"),
                               ("yubikey-remove", "Remove one registration from the unlocked vault")):
        key_parser = commands.add_parser(command, help=help_text)
        key_parser.add_argument("--key", metavar="KEY_ID", help="Registration ID from yubikey-list; required with multiple keys")
    commands.add_parser("yubikey-cancel", help="Cancel a pending YubiKey operation")
    put = commands.add_parser("put", help="Add or replace a password using a hidden prompt")
    put.add_argument("name")
    put.add_argument("--enter", action="store_true", help="Press Enter after typing this password")
    put.add_argument("--comment", action="store_true", help="Also prompt for a comment")
    put.add_argument("--keyboard", choices=("desktop", "serial"), help="Typing device; preserve existing choice if omitted")
    put.add_argument("--serial-layout", choices=tuple(SERIAL_LAYOUTS), help="Receiving USB keyboard layout (se or us)")
    comment = commands.add_parser("comment", help="Edit a password's comment using a hidden prompt")
    comment.add_argument("name")
    delete = commands.add_parser("delete", help="Delete a saved password")
    delete.add_argument("name")
    typing = commands.add_parser("type", help="Type into the focused window; prints no password to stdout")
    typing.add_argument("name")
    enter = typing.add_mutually_exclusive_group()
    enter.add_argument("--enter", dest="enter", action="store_true", default=None)
    enter.add_argument("--no-enter", dest="enter", action="store_false")
    commands.add_parser("buttons", help="Show Stream Deck button assignments (requires unlock)")
    assign = commands.add_parser("assign", help="Assign a saved password to Pass 1–5")
    assign.add_argument("slot", type=int, choices=PASSWORD_SLOTS)
    assign.add_argument("name", nargs="?", help="Omit to unassign the button")
    slot_type = commands.add_parser("type-slot", help="Type the password assigned to a Stream Deck button")
    slot_type.add_argument("slot", type=int, choices=PASSWORD_SLOTS)
    slot_enter = slot_type.add_mutually_exclusive_group()
    slot_enter.add_argument("--enter", dest="enter", action="store_true", default=None)
    slot_enter.add_argument("--no-enter", dest="enter", action="store_false")
    timeout = commands.add_parser("timeout", help="Set idle auto-lock seconds (30–86400; 0 disables idle locking)")
    timeout.add_argument("seconds", type=int)
    repeat = commands.add_parser("repeat-block", help="Seconds during which the same password or token is not typed "
                                 "again (0–60, decimals allowed; 0 turns it off)")
    repeat.add_argument("seconds", type=float)
    history = commands.add_parser("history", help="Show password-use history (requires unlock)")
    history.add_argument("--limit", type=int, default=200)
    commands.add_parser("hotp-list", help="List HOTP token names and counters; no secrets")
    create = commands.add_parser("hotp-create", help="Create a new Duo-compatible HOTP 6-digit token")
    create.add_argument("name")
    create.add_argument("--enter", action="store_true")
    hotp_type = commands.add_parser("hotp-type", help="Consume and type the next HOTP code into the focused window")
    hotp_type.add_argument("name")
    hotp_enter = hotp_type.add_mutually_exclusive_group()
    hotp_enter.add_argument("--enter", dest="enter", action="store_true", default=None)
    hotp_enter.add_argument("--no-enter", dest="enter", action="store_false")
    export = commands.add_parser("hotp-export", help="Export Duo CSV to a NEW private file; requires master password")
    export.add_argument("name")
    export.add_argument("output", help="New CSV file; includes the token secret")
    remove = commands.add_parser("hotp-delete", help="Delete a local HOTP token; requires master password")
    remove.add_argument("name")
    resync = commands.add_parser("hotp-resync", help="Display three consecutive codes for Duo's Resync Token screen")
    resync.add_argument("name")
    return result


def hidden_prompt(label):
    if not sys.stdin.isatty():
        raise VaultError("Run this command in an interactive terminal for a hidden password prompt.")
    return getpass.getpass(label)


def main(argv=None):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    args = parser().parse_args(argv)
    try:
        command = args.command or "gui"
        if command == "gui":
            from .gui import run
            run()
            return
        if command == "agent":
            from .service import main as serve_headless
            serve_headless()
            return
        fields = {}
        if command == "yubikey-list":
            status = rpc("status")
            if "yubikeys" not in status:
                raise VaultError("Restart Deck Vault to use multiple keys.")
            print(json.dumps(status["yubikeys"], indent=2))
            return
        if command == "change-master":
            status = rpc("status")
            if status["locked"]:
                raise VaultError("Unlock the vault before changing its master password.")
            fields["password"] = hidden_prompt("Current master password: ")
            fields["new_password"] = hidden_prompt("New master password (at least 12 characters): ")
            if fields["new_password"] != hidden_prompt("Confirm new master password: "):
                raise VaultError("New master passwords do not match.")
            if len(status.get("yubikeys", [])) > 1:
                progress = rpc("change-master-begin", **fields)
                fields.clear()
                try:
                    while not progress["done"]:
                        key = progress["key"]
                        input(f'Connect only {key["name"]} ({progress["number"]}/{progress["total"]}) and press Enter: ')
                        pin = hidden_prompt("FIDO2 PIN for this key: ") if key["mode"] == "pin" else None
                        print("Touch this key when it flashes.", file=sys.stderr)
                        progress = rpc("change-master-next", key_id=key["id"], pin=pin)
                        pin = None
                finally:
                    if not progress["done"]:
                        rpc("yubikey-cancel")
                print("Master password changed. All registered YubiKeys preserved. Vault locked.")
                return
            if status.get("yubikey_mode") == "pin":
                fields["pin"] = hidden_prompt("YubiKey PIN: ")
            if status.get("yubikey_mode"):
                print("Touch the enrolled YubiKey to preserve its access.", file=sys.stderr)
        elif command == "assign":
            fields = {"slot": args.slot, "name": args.name}
        elif command == "type-slot":
            fields = {"slot": args.slot, "enter": args.enter}
        elif command in ("yubikey-enroll", "yubikey-remove"):
            status = rpc("status")
            if "yubikeys" not in status:
                raise VaultError("Restart Deck Vault before changing key registrations.")
            if command == "yubikey-remove":
                fields["key_id"] = Vault.select_yubikey(status["yubikeys"], args.key)["id"]
            else:
                fields.update(name=args.name, password=hidden_prompt("Master password: "))
                fields.update(pin=hidden_prompt("YubiKey PIN (enrollment only for touch mode): "), mode=args.mode)
                print("Touch your YubiKey when it flashes. Enrollment requires two touches.", file=sys.stderr)
        elif command == "yubikey-unlock":
            status = rpc("status")
            if "yubikeys" not in status:
                raise VaultError("Restart Deck Vault to select a key.")
            selected = Vault.select_yubikey(status["yubikeys"], args.key)
            fields["key_id"] = selected["id"]
            mode = selected["mode"]
            if mode == "pin":
                fields["pin"] = hidden_prompt("YubiKey PIN: ")
            print("Touch your YubiKey when it flashes.", file=sys.stderr)
        elif command in ("init", "unlock"):
            fields["password"] = hidden_prompt("Master password: ")
            if command == "init" and fields["password"] != hidden_prompt("Confirm master password: "):
                raise VaultError("Master passwords do not match.")
        elif command in ("hotp-export", "hotp-delete"):
            fields = {"name": args.name, "password": hidden_prompt("Master password: ")}
        elif command == "hotp-create":
            fields = {"name": args.name, "enter": args.enter}
        elif command == "put":
            fields = {"name": args.name, "secret": hidden_prompt("Password to save: "), "enter": args.enter}
            if args.comment:
                fields["comment"] = hidden_prompt("Comment (empty to clear): ")
            if args.keyboard is not None:
                fields["typing_backend"] = args.keyboard
            if args.serial_layout is not None:
                fields["serial_layout"] = args.serial_layout
        elif command == "comment":
            fields = {"name": args.name, "comment": hidden_prompt("Comment (empty to clear): ")}
        elif command in ("type", "delete", "hotp-type", "hotp-resync"):
            fields = {"name": args.name}
            if command == "hotp-resync" and not sys.stdout.isatty():
                raise VaultError("Run HOTP resync in an interactive terminal; codes are sensitive.")
            if command in ("type", "hotp-type"):
                fields["enter"] = args.enter
        elif command in ("timeout", "repeat-block"):
            fields = {"seconds": args.seconds}
        elif command == "serial-port":
            fields = {"port": args.port}
        elif command == "history":
            fields = {"limit": args.limit}
        result = rpc(command, **fields)
        fields.clear()
        if command == "change-master":
            print("Master password changed. Vault locked; unlock with the new password or your enrolled YubiKey.")
        if command == "hotp-export":
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(result + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            result = None
            print("Private CSV written. Import as HOTP 6-digit in Duo, then assign it to your user.")
        if result is not None:
            print(json.dumps(result, indent=2))
    except (VaultError, OSError) as error:
        print(f"deck-vault: {error}", file=sys.stderr)
        if args.command in ("type", "type-slot", "hotp-type") and shutil.which("notify-send"):
            try:
                subprocess.run(["notify-send", "--app-name=Deck Vault", "Deck Vault", str(error)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        raise SystemExit(1)
    except (KeyboardInterrupt, EOFError):
        if args.command in ("yubikey-enroll", "yubikey-unlock", "change-master"):
            try:
                rpc("yubikey-cancel")
            except (VaultError, OSError):
                pass
        raise SystemExit(130)


if __name__ == "__main__":
    main()
