"""Prepare Deck Vault layouts while preserving unrelated OpenDeck actions."""
import base64
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import time

from .storage import VaultError, atomic_write
from .paths import launcher_path

RUN_COMMAND = "com.amansprojects.starterpack.runcommand"
VAULT_PROFILE = "Deck Vault"


# An empty path makes OpenDeck fall back to the action icon. A valid transparent
# SVG leaves only the configured background colour and label visible.
BLANK_BUTTON_IMAGE = "data:image/svg+xml;base64," + base64.b64encode(
    b'<svg xmlns="http://www.w3.org/2000/svg" width="144" height="144"></svg>').decode("ascii")


def key_context(index):
    """OpenDeck's name for a key: controller, slot number, place within a multi-action.

    OpenDeck looks a key up by slot number. A key named otherwise still runs its
    command, but cannot be redrawn after a press and stays black.
    """
    return f"Keypad.{index}.0"


def run_command_template(profiles):
    """A Run Command key to copy OpenDeck's own action description from, if any exists."""
    for profile in profiles:
        for key in profile.get("keys", []):
            if key and key.get("action", {}).get("uuid") == RUN_COMMAND:
                return key
    return None


def commands(profile):
    """Each key's Run Command line as an argument list; None for anything else."""
    result = []
    for key in profile.get("keys", []):
        try:
            result.append(shlex.split(key["settings"]["down"]) if key["action"]["uuid"] == RUN_COMMAND else None)
        except (TypeError, KeyError, ValueError, AttributeError):
            result.append(None)
    return result


def hotp_button(profile, executable, index=5, name="duo", template=None):
    """Add one token action to an empty second-row slot; preserve every other key.

    template: a Run Command key from another deck, for a deck that has none yet.
    """
    keys = profile.get("keys", [])
    if len(keys) != 15 or type(index) is not int or not 5 <= index < 10:
        raise VaultError("Choose a second-row slot on the 15-key Stream Deck.")
    if keys[index] is not None:
        raise VaultError("The chosen second-row key is occupied. No action was replaced.")
    template = run_command_template([profile]) or template
    if template is None:
        raise VaultError("No Run Command action available as a template.")
    result = copy.deepcopy(profile)
    key = copy.deepcopy(template)
    key.update(context=key_context(index), current_state=0, children=None)
    command = shlex.join([str(Path(executable).resolve()), "hotp-type", name])
    key["settings"] = {"down": command, "up": "", "rotate": "", "file": "", "show": False}
    for state in key["states"]:
        state.update(text="Duo\nHOTP", text_override="Duo\nHOTP", image=BLANK_BUTTON_IMAGE, image_override=BLANK_BUTTON_IMAGE,
                     background_colour="#25436B", size=24, style="Bold", stroke_size=1,
                     alignment="middle", show=True)
    result["keys"][index] = key
    return result


def vault_buttons_installed(profile, executable):
    """True when this deck already has Pass 1–5 on its bottom row for this launcher."""
    executable = str(Path(executable).resolve())
    found = commands(profile)
    return len(found) == 15 and all(
        found[9 + slot] == [executable, "type-slot", str(slot)] for slot in range(1, 6))


def bottom_row(profile, executable, template=None):
    """Add Pass 1–5 to an empty bottom row and vault controls to free row-two keys.

    template: a Run Command key from another deck, for a deck that has none yet.
    """
    keys = profile.get("keys", [])
    if len(keys) != 15:
        raise VaultError("Expected a 15-key Stream Deck MK.2 profile.")
    if any(key is not None for key in keys[10:15]):
        raise VaultError("Bottom row is occupied. Refusing to replace existing actions.")
    template = run_command_template([{"keys": keys[:10]}]) or template
    if template is None:
        raise VaultError("No Run Command action available as a profile template. Add one Run Command action in OpenDeck first.")
    free = [index for index in range(5, 10) if keys[index] is None]
    if len(free) < 2:
        raise VaultError("Two free second-row buttons are needed for Open Vault and Lock Vault. No actions changed.")
    executable = str(Path(executable).resolve())
    result = copy.deepcopy(profile)

    def install(index, title, arguments, colour):
        key = copy.deepcopy(template)
        key.update(context=key_context(index), current_state=0, children=None)
        key["settings"] = {"down": shlex.join([executable, *arguments]), "up": "", "rotate": "", "file": "", "show": False}
        for state in key["states"]:
            state.update(text=title, text_override=title, image=BLANK_BUTTON_IMAGE, image_override=BLANK_BUTTON_IMAGE,
                         background_colour=colour, size=24, style="Bold", stroke_size=1,
                         alignment="middle", show=True)
        result["keys"][index] = key

    # The two rightmost free second-row keys; occupied keys are never replaced.
    install(free[-2], "Open\nVault", ["gui"], "#163B50")
    install(free[-1], "Lock\nVault", ["lock"], "#703330")
    for slot in range(1, 6):
        install(9 + slot, f"Pass\n{slot}", ["type-slot", str(slot)], "#254D43")
    return result


def renamed(profile, executable):
    """Give this launcher's keys their slot's name; the profile itself when all are right.

    Version 0.1.0 named keys by column and row, which is only right on the top row.
    OpenDeck stores a key's picture under its name, so the picture is set again.
    """
    executable = str(Path(executable).resolve())
    result = profile
    for index, command in enumerate(commands(profile)):
        if not command or command[0] != executable or profile["keys"][index].get("context") == key_context(index):
            continue
        if result is profile:
            result = copy.deepcopy(profile)
        key = result["keys"][index]
        key["context"] = key_context(index)
        for state in key.get("states", []):
            state.update(image=BLANK_BUTTON_IMAGE, image_override=BLANK_BUTTON_IMAGE)
    return result


def desktop_layout(profile, executable, template=None, hotp=None):
    """Everything the installer puts on one deck; None when it is all there already.

    Pass 1–5 and the two vault controls always; with hotp, also a button typing the
    token of that name. Nothing is changed unless all of it fits.
    """
    updated = renamed(profile, executable)
    if not vault_buttons_installed(updated, executable):
        updated = bottom_row(updated, executable, template)
    if hotp and [str(Path(executable).resolve()), "hotp-type", hotp] not in commands(updated):
        index = next((i for i in range(5, 10) if updated["keys"][i] is None), None)
        if index is None:
            raise VaultError("No free second-row button for the HOTP token. No actions changed.")
        updated = hotp_button(updated, executable, index, hotp, template)
    return None if updated is profile else updated


def deck_serials(config):
    """Serial numbers of the Stream Decks OpenDeck knows."""
    return [device.stem[3:] for device in sorted(Path(config).glob("sd-*.json"))]


def profile_files(config):
    return [path for path in sorted(Path(config).glob("sd-*/*.json"))]


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        raise VaultError(f"Cannot read {Path(path).name}.") from None


def deck_changes(config, serial, executable, template=None, profile=VAULT_PROFILE, hotp=None):
    """What to write for one deck, as {path: content}; empty when it is fully set up.

    The vault buttons get a profile of their own, which becomes the selected one.
    No other profile is read or changed.
    """
    if (not isinstance(profile, str) or not profile.strip() or profile.startswith(".")
            or Path(profile).name != profile or not profile.isprintable()):
        raise VaultError("Choose a plain profile name.")
    config = Path(config)
    device_file, vault_file = config / f"sd-{serial}.json", config / f"sd-{serial}" / f"{profile}.json"
    selected = read_json(device_file).get("selected_profile")
    if not isinstance(selected, str) or Path(selected).name != selected:
        raise VaultError(f"Unexpected selected profile name for {serial}.")
    if vault_file.exists():
        vault = read_json(vault_file)
        if not isinstance(vault, dict) or not isinstance(vault.get("keys"), list):
            raise VaultError("Its profile could not be read.")
    else:
        vault = {"keys": [None] * 15, "sliders": [], "infobars": []}
    updated = desktop_layout(vault, executable, template, hotp) or vault
    changes = {}
    if updated != vault or not vault_file.exists():
        changes[vault_file] = updated
        if selected != profile:
            # Only when something was installed: a later run must not undo the user's own choice.
            changes[device_file] = {"selected_profile": profile}
    return changes


def install_decks(config, executable, only=None, profile=VAULT_PROFILE, hotp=None, write=True):
    """Set up each known deck, or only the one named. Returns {serial: (state, detail)}.

    A person may own several decks (one at home, one at work); every deck gets the
    same profile, and a deck without any Run Command key borrows another deck's as
    its template. A deck that cannot take everything is left untouched ("skipped").
    Changed profiles are backed up beside the original first. state is "installed",
    "pending" (write=False), "current" or "skipped".
    """
    config = Path(config)
    serials = deck_serials(config)
    if not serials:
        raise VaultError("OpenDeck knows no Stream Deck yet. Connect one and open OpenDeck first.")
    if only is not None and only not in serials:
        raise VaultError(f"OpenDeck knows no Stream Deck {only}. Known: {', '.join(serials)}.")
    readable = []
    for path in profile_files(config):
        try:
            content = read_json(path)
        except VaultError:
            continue
        if isinstance(content, dict) and isinstance(content.get("keys"), list):
            readable.append(content)
    template = run_command_template(readable)
    outcomes = {}
    for serial in serials:
        if only not in (None, serial):
            continue
        try:
            changes = deck_changes(config, serial, executable, template, profile, hotp)
        except VaultError as error:
            outcomes[serial] = ("skipped", str(error))
            continue
        if not changes:
            outcomes[serial] = ("current", "Already installed.")
        elif not write:
            outcomes[serial] = ("pending", "Ready to install.")
        else:
            stamp, backups = time.time_ns(), []
            for path in changes:
                if path.parent != config and path.exists():
                    backups.append(path.with_name(path.name + f".deck-vault-{stamp}.bak"))
                    atomic_write(backups[-1], path.read_bytes())
            # Profiles first: the deck must never select a profile that is not there yet.
            for path, content in sorted(changes.items(), key=lambda item: item[0].parent == config):
                atomic_write(path, (json.dumps(content, indent=2) + "\n").encode())
            detail = f"Profile “{profile}” is selected."
            if backups:
                detail += " Backup: " + ", ".join(str(backup) for backup in backups)
            outcomes[serial] = ("installed", detail)
    return outcomes


@contextmanager
def opendeck_stopped():
    """Stop OpenDeck while its profiles are edited, and start it again if it was running."""
    listing = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "opendeck"], capture_output=True, text=True)
    pids = [int(pid) for pid in listing.stdout.split()]

    def alive(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] != "Z"
        except (FileNotFoundError, IndexError):
            return False
    stopped = False
    try:
        for pid in pids:
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while any(alive(pid) for pid in pids):
            if time.monotonic() > deadline:
                raise VaultError("OpenDeck did not exit; no profile was edited.")
            time.sleep(0.1)
        stopped = True
        yield
    finally:
        if pids and stopped:
            subprocess.Popen(["/usr/bin/opendeck", "--hide"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def install(config, executable, only=None, profile=VAULT_PROFILE, hotp=None):
    """Check every deck first; stop OpenDeck only if a profile really needs editing."""
    plan = install_decks(config, executable, only, profile, hotp, write=False)
    if any(state == "pending" for state, _ in plan.values()):
        with opendeck_stopped():
            # Read again after shutdown so changes flushed by OpenDeck are preserved.
            return install_decks(config, executable, only, profile, hotp)
    return plan


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Prepare five bottom-row password keys and row-two vault controls without editing the live file")
    parser.add_argument("profile", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--executable", type=Path, default=launcher_path())
    args = parser.parse_args()
    updated = bottom_row(json.loads(args.profile.read_text()), args.executable)
    args.output.write_text(json.dumps(updated, indent=2) + "\n")


if __name__ == "__main__":
    main()
