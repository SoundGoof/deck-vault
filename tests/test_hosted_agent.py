"""The agent lives inside the app's process; nothing is started on demand."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from deck_vault import service
from deck_vault.service import HostedAgent, rpc
from deck_vault.storage import VaultError

MASTER = "a long hosted agent test master"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    directory = tmp_path / "run"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(directory))
    monkeypatch.setenv("DECK_VAULT_DATA_DIR", str(tmp_path / "data"))
    # No desktop services: lock monitoring is unavailable, as in a build container.
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=" + str(tmp_path / "no-bus"))
    return directory


def test_requests_fail_instead_of_starting_an_agent(runtime):
    with pytest.raises(VaultError, match="not running"):
        rpc("status")
    assert not (runtime / "deck-vault/agent.sock").exists()
    (runtime / "deck-vault/agent.sock").touch()  # A stale file is not a running agent.
    with pytest.raises(VaultError, match="not running"):
        rpc("status")


def test_hosted_agent_serves_until_closed_and_forgets_the_key(runtime):
    shown = []
    host = HostedAgent(lambda: shown.append(True))
    assert host.start()
    try:
        assert host.thread.name == "deck-vault-agent" and host.thread.daemon
        socket_path = runtime / "deck-vault/agent.sock"
        assert socket_path.stat().st_mode & 0o777 == 0o600
        assert rpc("status")["locked"] and not rpc("status")["initialized"]
        rpc("init", password=MASTER)
        rpc("put", name="entry", secret="hosted secret")
        assert not rpc("status")["locked"]
        rpc("show")
        assert shown == [True]
        second = HostedAgent()
        assert not second.start()  # One agent per session; the first keeps serving.
        second.close()
        assert [entry["name"] for entry in rpc("list")] == ["entry"]
    finally:
        host.close()
    assert not host.thread.is_alive() and not host.hosting
    assert not socket_path.exists()
    with pytest.raises(VaultError, match="not running"):
        rpc("status")
    restarted = HostedAgent()
    assert restarted.start()
    try:
        assert rpc("status")["locked"] and rpc("status")["initialized"]
        with pytest.raises(VaultError, match="without a window"):
            rpc("show")
    finally:
        restarted.close()


def test_startup_failure_is_reported_not_hung(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    host = HostedAgent()
    with pytest.raises(VaultError, match="XDG_RUNTIME_DIR"):
        host.start()
    host.close()


def test_agent_callbacks_use_a_private_main_context(runtime):
    GLib = pytest.importorskip("gi.repository.GLib")
    seen = []
    original = service.Agent.input

    def record(agent):
        seen.append(GLib.MainContext.ref_thread_default())
        return original(agent)
    service.Agent.input = record
    host = HostedAgent()
    try:
        assert host.start()
    finally:
        service.Agent.input = original
        host.close()
    # The GUI toolkit owns the default context on the main thread.
    assert seen and seen[0] != GLib.MainContext.default()
    assert GLib.MainContext.ref_thread_default() == GLib.MainContext.default()


def test_agent_survives_a_failing_desktop_connection_and_fails_closed(runtime, monkeypatch):
    events = []

    class Broken:
        ready = False

        def pump(self):
            events.append("pump")
            if events.count("pump") <= 3:
                raise RuntimeError("keymap unreadable")

        def close(self):
            events.append("close")

    def broken_input(agent):
        agent.keyboard = agent.keyboard or Broken()
        return agent.keyboard
    monkeypatch.setattr(service.Agent, "input", broken_input)
    host = HostedAgent()
    assert host.start()
    try:
        deadline = time.monotonic() + 10
        while events.count("pump") <= 3:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        # The loop outlived the failures, dropped the input session and stayed locked.
        assert host.thread.is_alive() and host.hosting and "close" in events
        assert rpc("status")["locked"]
    finally:
        host.close()
    assert host.error is None


def test_headless_agent_runs_in_foreground_and_stops_cleanly(runtime):
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(root), os.environ.get("PYTHONPATH")]))}
    command = [sys.executable, "-m", "deck_vault.cli", "agent"]
    agent = subprocess.Popen(command, env=environment, cwd=runtime)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                status = rpc("status")
                break
            except VaultError:
                assert agent.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
        assert status["locked"] and not status["keyboard_ready"]
        duplicate = subprocess.run(command, env=environment, cwd=runtime, capture_output=True, text=True, timeout=20)
        assert duplicate.returncode == 1 and "already running" in duplicate.stderr
        assert rpc("status")["locked"]
        agent.send_signal(signal.SIGTERM)
        assert agent.wait(timeout=10) == 0
        assert not (runtime / "deck-vault/agent.sock").exists()
    finally:
        if agent.poll() is None:
            agent.kill()
            agent.wait()
