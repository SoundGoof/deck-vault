#!/usr/bin/env python3
"""Check Deck Vault against a real, headless GNOME Shell session.

Meant for a disposable container (the GitHub workflow's Fedora job), not a desktop
you are using. It starts GNOME Shell without a screen, runs the vault agent beside
it with a throwaway vault, and checks what unit tests can only simulate:

- GNOME's screen lock is found, and locking the screen locks the vault;
- nothing can be read from the vault while GNOME reports the screen as locked;
- typing is refused until keyboard access has been granted;
- GNOME's portal accepts Deck Vault's identity and offers keyboard access.

The permission dialog itself needs a person, so real typing is not covered.

GNOME Shell only offers a screen lock when it finds a login manager and GDM on the
system bus. With --container the script starts a system bus and stands in for both
with python-dbusmock; that needs root and changes /etc and /run, so never use it
outside a container.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
MASTER = "throwaway gnome session check master"
SECRET = "not a real password"
INSIDE = "DECK_VAULT_GNOME_CHECK"
POLICY = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="root">
    <allow own="org.gnome.DisplayManager"/>
    <allow own="org.freedesktop.login1"/>
    <allow send_destination="org.gnome.DisplayManager"/>
    <allow send_destination="org.freedesktop.login1"/>
  </policy>
</busconfig>
"""


def wait_for(condition, what, seconds=60):
    deadline = time.monotonic() + seconds
    while True:
        result = condition()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise SystemExit(f"Timed out waiting for {what}.")
        time.sleep(0.2)


def gdbus(*arguments, system=True):
    return subprocess.run(["gdbus", "call", "--system" if system else "--session", *arguments],
                          capture_output=True, text=True).stdout


def owned(name, system=True):
    return "true" in gdbus("-d", "org.freedesktop.DBus", "-o", "/org/freedesktop/DBus",
                           "-m", "org.freedesktop.DBus.NameHasOwner", name, system=system)


def mock_system_services(processes):
    """A system bus with stand-ins for logind and GDM, so GNOME Shell enables its screen lock."""
    if os.getuid() != 0:
        raise SystemExit("--container needs root in a disposable container.")
    Path("/etc/dbus-1/system.d/deck-vault-gnome-check.conf").write_text(POLICY)
    for directory in ("/run/dbus", "/run/systemd/seats"):
        Path(directory).mkdir(parents=True, exist_ok=True)
    subprocess.run(["dbus-uuidgen", "--ensure"], check=True)
    if not Path("/run/dbus/system_bus_socket").exists():
        subprocess.run(["dbus-daemon", "--system", "--fork"], check=True)
    wait_for(lambda: Path("/run/dbus/system_bus_socket").exists(), "the system bus", 10)
    if not owned("org.freedesktop.login1"):
        processes.append(subprocess.Popen([sys.executable, "-m", "dbusmock", "--system", "--template", "logind"],
                                          stdout=subprocess.DEVNULL))
        wait_for(lambda: owned("org.freedesktop.login1"), "the login manager stand-in", 20)
        gdbus("-d", "org.freedesktop.login1", "-o", "/org/freedesktop/login1",
              "-m", "org.freedesktop.DBus.Mock.AddSession", "c1", "seat0", "0", "root", "true")
    if not owned("org.gnome.DisplayManager"):
        processes.append(subprocess.Popen([
            sys.executable, "-m", "dbusmock", "--system", "org.gnome.DisplayManager",
            "/org/gnome/DisplayManager/Manager", "org.gnome.DisplayManager.Manager"], stdout=subprocess.DEVNULL))
        wait_for(lambda: owned("org.gnome.DisplayManager"), "the GDM stand-in", 20)
        gdbus("-d", "org.gnome.DisplayManager", "-o", "/org/gnome/DisplayManager/Manager",
              "-m", "org.freedesktop.DBus.Mock.AddProperty", "org.gnome.DisplayManager.Manager", "Version", '<"51.0">')


def outer(arguments):
    """Arrange the environment, then run the checks inside a session bus of their own."""
    processes = []
    try:
        if arguments.container:
            mock_system_services(processes)
        # GNOME's helpers may still be writing their own files when the session ends.
        with tempfile.TemporaryDirectory(prefix="deck-vault-gnome-", ignore_cleanup_errors=True) as scratch:
            runtime = Path(scratch, "run")
            runtime.mkdir(mode=0o700)
            environment = {**os.environ, INSIDE: scratch, "XDG_RUNTIME_DIR": str(runtime),
                           "XDG_DATA_HOME": str(Path(scratch, "data")), "DECK_VAULT_DATA_DIR": str(Path(scratch, "vault")),
                           "XDG_CURRENT_DESKTOP": "GNOME", "XDG_SESSION_ID": "c1", "XDG_SESSION_TYPE": "wayland",
                           # Known to the session bus before GNOME's portal backend is started on demand.
                           "WAYLAND_DISPLAY": "wayland-deck-vault", "QT_QPA_PLATFORM": "offscreen"}
            if arguments.source:
                environment["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))
            environment.pop("DBUS_SESSION_BUS_ADDRESS", None)
            log = Path(scratch, "session.log")
            with log.open("w") as stream:
                # Run from the scratch folder so the installed package is the one under test.
                result = subprocess.run(["dbus-run-session", "--", sys.executable, str(Path(__file__).resolve())],
                                        env=environment, cwd=scratch, stderr=stream, timeout=300)
            if result.returncode:
                print("---- last lines of the session log ----")
                print("\n".join(log.read_text(errors="replace").splitlines()[-40:]))
            return result.returncode
    finally:
        for process in processes:
            process.terminate()


def inner():
    from gi.repository import Gio, GLib
    import deck_vault
    from deck_vault.portal import Keyboard, BUS, PATH, INTERFACE
    from deck_vault.service import rpc
    from deck_vault.storage import VaultError

    scratch = Path(os.environ[INSIDE])
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def session_owned(name):
        return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                             GLib.Variant("(s)", (name,)), None, Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]

    def screen_saver(method, *values):
        parameters = GLib.Variant("(b)", values) if values else None
        return bus.call_sync("org.gnome.Shell.ScreenShield", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver", method,
                             parameters, None, Gio.DBusCallFlags.NONE, 5000, None).unpack()

    def refused(message, command, **fields):
        try:
            rpc(command, **fields)
        except VaultError as error:
            assert message in str(error), f"{command}: expected “{message}”, got “{error}”"
            return
        raise AssertionError(f"{command} should have been refused with “{message}”.")

    def step(text):
        print("ok:", text, flush=True)

    print("Deck Vault under test:", Path(deck_vault.__file__).parent, flush=True)
    shell = subprocess.Popen(["gnome-shell", "--headless", "--wayland", "--no-x11", "--virtual-monitor", "1280x720",
                              "--wayland-display", os.environ["WAYLAND_DISPLAY"]],
                             stdout=(scratch / "shell.log").open("w"), stderr=subprocess.STDOUT)
    agent = None
    try:
        def shell_ready():
            if shell.poll() is not None:
                print((scratch / "shell.log").read_text(errors="replace")[-3000:])
                raise SystemExit("GNOME Shell exited during startup.")
            return session_owned("org.gnome.Shell.ScreenShield")
        wait_for(shell_ready, "GNOME Shell's screen lock service", 90)
        version = subprocess.run(["gnome-shell", "--version"], capture_output=True, text=True).stdout.strip()
        step(f"{version} is running headless and offers a screen lock")
        assert screen_saver("GetActive") == (False,)

        agent = subprocess.Popen([sys.executable, "-m", "deck_vault.cli", "agent"], cwd=scratch)

        def agent_ready():
            assert agent.poll() is None, "The vault agent exited during startup."
            try:
                return rpc("status")
            except VaultError:
                return None
        status = wait_for(agent_ready, "the vault agent", 30)
        assert status["locked"] and not status["initialized"] and not status["keyboard_ready"]
        rpc("init", password=MASTER)
        rpc("put", name="probe", secret=SECRET)
        assert rpc("get-secret", name="probe", purpose="show") == SECRET
        step("the agent runs beside GNOME with an unlocked throwaway vault")

        refused("Enable keyboard access", "type", name="probe")
        assert not rpc("status")["locked"]
        step("typing is refused until keyboard access has been granted")

        screen_saver("SetActive", True)
        wait_for(lambda: screen_saver("GetActive") == (True,), "GNOME to report the screen as locked", 20)
        wait_for(lambda: rpc("status")["locked"], "the vault to lock after GNOME locked the screen", 20)
        step("locking the GNOME screen locks the vault")

        time.sleep(1.1)  # The agent spaces unlock attempts a second apart.
        rpc("unlock", password=MASTER)
        assert not rpc("status")["locked"]
        refused("Desktop is locked", "get-secret", name="probe", purpose="show")
        assert rpc("status")["locked"]
        step("nothing can be read from the vault while GNOME reports the screen as locked")

        screen_saver("SetActive", False)
        wait_for(lambda: screen_saver("GetActive") == (False,), "GNOME to report the screen as unlocked", 20)
        time.sleep(1.1)
        rpc("unlock", password=MASTER)
        assert rpc("get-secret", name="probe", purpose="show") == SECRET
        assert [event["result"] for event in rpc("history")] == ["retrieved-for-show", "failed", "retrieved-for-show"]
        step("after GNOME unlocks, the vault can be unlocked and used again")

        # The same portal calls the app makes, up to the point where GNOME asks the person.
        keyboard = Keyboard(lambda: None)
        try:
            keyboard.register_app()
            devices = bus.call_sync(BUS, PATH, "org.freedesktop.DBus.Properties", "Get",
                                    GLib.Variant("(ss)", (INTERFACE, "AvailableDeviceTypes")), None,
                                    Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
            assert devices & 1, f"GNOME's portal offers no keyboard device (AvailableDeviceTypes={devices})."
            session = keyboard.request("CreateSession", "(a{sv})", (), {
                "session_handle_token": GLib.Variant("s", "deck_vault_gnome_check")})["session_handle"]
            keyboard.session = session
            keyboard.request("SelectDevices", "(oa{sv})", (session,), {"types": GLib.Variant("u", 1)})
            assert not keyboard.ready
        finally:
            keyboard.close()
        step("GNOME's portal accepts Deck Vault's identity and offers keyboard access")
        print("GNOME session check passed.")
    finally:
        for process in filter(None, (agent, shell)):
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--container", action="store_true",
                        help="Start a system bus with stand-ins for logind and GDM (root, disposable container only)")
    parser.add_argument("--source", action="store_true",
                        help="Test this checkout instead of the installed package (its launcher must still be installed)")
    arguments = parser.parse_args()
    if INSIDE in os.environ:
        inner()
    else:
        raise SystemExit(outer(arguments))


if __name__ == "__main__":
    main()
