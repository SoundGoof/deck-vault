import os
import pty
import threading
import termios
from contextlib import contextmanager

import pytest

from deck_vault.serial_keyboard import SerialConnection, SerialKeyboard, RELEASE, frame, reports_for_text
from deck_vault.storage import VaultError


def test_documented_frames_and_layouts():
    assert frame(1).hex() == "57ab00010003"
    assert frame(2, RELEASE).hex() == "57ab00020800000000000000000c"
    assert reports_for_text("a", layout="us") == [bytes.fromhex("0000040000000000")]
    assert reports_for_text("A", layout="se") == [bytes.fromhex("0200040000000000")]
    assert reports_for_text("@", layout="us") != reports_for_text("@", layout="se")
    assert reports_for_text("()", layout="se") == [bytes.fromhex("0200250000000000"), bytes.fromhex("0200260000000000")]
    assert reports_for_text("åäö", layout="se")
    assert reports_for_text("^", layout="se") == [bytes.fromhex("0200300000000000"), bytes.fromhex("00002c0000000000")]
    assert reports_for_text("x", True, "us")[-1] == bytes.fromhex("0000280000000000")
    for text, layout in (("å", "us"), ("test🦊", "se"), ("x" * 501, "us"), ("text", "invalid")):
        with pytest.raises(VaultError):
            reports_for_text(text, layout=layout)


class FakeConnection:
    def __init__(self):
        self.reports = []
        self.connected = True
        self.caps = False
        self.fail_press = False
        self.on_press = lambda: None
        self.opened = False
        self.cleaned = False

    def __enter__(self):
        self.opened = True
        return self

    def __exit__(self, *unused):
        pass

    def info(self, guard=lambda: None):
        guard()
        return {"connected": self.connected, "caps_lock": self.caps, "version": 0x38}

    def request(self, command, data, guard):
        guard()
        assert command == 2
        self.reports.append(data)
        if data != RELEASE:
            self.on_press()
            if self.fail_press:
                raise VaultError("Lost acknowledgement")

    def release(self):
        self.cleaned = True
        self.reports.append(RELEASE)


def keyboard(connection):
    return SerialKeyboard("test-only", 9600, lambda *args: connection)


def test_enter_and_release_sequence():
    connection = FakeConnection()
    keyboard(connection).type_text("a", True, "us")
    assert connection.reports == [bytes.fromhex("0000040000000000"), RELEASE,
                                  bytes.fromhex("0000280000000000"), RELEASE, RELEASE]
    assert connection.cleaned


def test_swedish_caret_commits_before_next_letter():
    connection = FakeConnection()
    keyboard(connection).type_text("^z^^ ", False, "se")
    caret = bytes.fromhex("0200300000000000")
    space = bytes.fromhex("00002c0000000000")
    z = bytes.fromhex("00001d0000000000")
    presses = [caret, space, z, caret, space, caret, space, space]
    assert connection.reports == [report for press in presses for report in (press, RELEASE)] + [RELEASE]
    assert reports_for_text("^", layout="us") == [bytes.fromhex("0200230000000000")]


def test_preflight_sends_nothing_and_probe_never_types():
    connection = FakeConnection()
    with pytest.raises(VaultError):
        keyboard(connection).type_text("abc🦊")
    assert not connection.opened and connection.reports == []
    assert keyboard(connection).probe()["connected"]
    assert connection.reports == []


@pytest.mark.parametrize("condition", ["caps", "disconnected", "lock"])
def test_not_ready_never_sends_keys(condition):
    connection = FakeConnection()
    connection.caps = condition == "caps"
    connection.connected = condition != "disconnected"
    def guard():
        if condition == "lock":
            raise VaultError("Vault locked")
    with pytest.raises(VaultError):
        keyboard(connection).type_text("test", guard=guard)
    assert connection.reports == []


@pytest.mark.parametrize("failure", ["ack", "lock"])
def test_interruption_releases_keys_without_retrying_password(failure):
    connection = FakeConnection()
    connection.fail_press = failure == "ack"
    locked = False
    def lock():
        nonlocal locked
        locked = True
    if failure == "lock":
        connection.on_press = lock
    def guard():
        if locked:
            raise VaultError("Vault locked")
    with pytest.raises(VaultError):
        keyboard(connection).type_text("abc", guard=guard)
    assert connection.reports == [reports_for_text("a")[0], RELEASE]
    assert connection.cleaned


@contextmanager
def device(response):
    master, slave = pty.openpty()
    path = os.ttyname(slave)
    packets, errors = [], []
    def serve():
        try:
            packet = bytearray()
            while len(packet) < 5 or len(packet) < packet[4] + 6:
                packet.extend(os.read(master, 64))
            packets.append(bytes(packet))
            reply = response(bytes(packet))
            # Fragment the response to exercise the serial frame accumulator.
            for byte in reply:
                os.write(master, bytes([byte]))
        except OSError as error:
            errors.append(error)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield path, packets
    finally:
        thread.join(timeout=1)
        os.close(master)
        os.close(slave)
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert not errors


def test_real_serial_transport_probe_fragmented_reply():
    with device(lambda request: frame(0x81, bytes([0x38, 1, 0, 0, 0, 0, 0, 0]))) as (path, packets):
        result = SerialKeyboard(path).probe()
        assert result["version"] == 0x38 and result["connected"] and not result["caps_lock"]
        assert packets == [frame(1)]


@pytest.mark.parametrize("response", [
    b"\x57\xab\x00\x82\x01\x00\x00",  # Incorrect checksum.
    frame(0x82, b"\x01"),  # Device rejects command.
    frame(0x81, b"\x00"),  # Wrong command in reply.
    b"bad response",
    b"",  # Timeout.
])
def test_bad_acknowledgements_stop_transport(response):
    with device(lambda request: response) as (path, packets):
        with SerialConnection(path) as connection:
            with pytest.raises(VaultError):
                connection.request(2, RELEASE, timeout=.1)
        assert packets == [frame(2, RELEASE)]


def test_normal_files_cannot_be_serial_ports(tmp_path):
    path = tmp_path / "not-a-port"
    path.write_text("Untouched")
    with pytest.raises(VaultError, match="Cannot open"):
        SerialKeyboard(str(path)).probe()
    assert path.read_text() == "Untouched"


def test_disconnect_during_cleanup_does_not_mask_original_failure(monkeypatch):
    connection = SerialConnection("unused")
    connection.fd = 123
    connection.original = []
    connection.exclusive = True
    closed = []
    def disconnected(*args):
        raise termios.error("Disconnected")
    monkeypatch.setattr(termios, "tcsetattr", disconnected)
    monkeypatch.setattr(termios, "tcflush", disconnected)
    monkeypatch.setattr("deck_vault.serial_keyboard.fcntl.ioctl", lambda *args: None)
    monkeypatch.setattr(os, "close", closed.append)
    connection.release()
    connection.__exit__(None, None, None)
    assert closed == [123] and connection.fd is None


def test_discovery_prefers_stable_aliases_and_deduplicates(tmp_path):
    from deck_vault.serial_keyboard import serial_ports
    dev, sys = tmp_path / "dev", tmp_path / "sys"
    (dev / "serial/by-id").mkdir(parents=True)
    (dev / "serial/by-path").mkdir()
    first, second = dev / "ttyUSB0", dev / "ttyACM0"
    first.touch()
    second.touch()
    alias = dev / "serial/by-id/usb-1a86_USB_Serial-if00-port0"
    alias.symlink_to(first)
    (dev / "serial/by-path/usb-port1").symlink_to(first)
    (dev / "serial/by-id/disconnected").symlink_to(dev / "ttyUSB9")
    assert serial_ports(dev, sys) == [
        {"port": str(alias), "candidate": True},
        {"port": str(second), "candidate": False},
    ]


def test_discovery_detects_wch_vendor_without_alias(tmp_path):
    from deck_vault.serial_keyboard import serial_ports
    dev, sys = tmp_path / "dev", tmp_path / "sys"
    dev.mkdir()
    (dev / "ttyUSB2").touch()
    usb = tmp_path / "usb-device"
    (usb / "interface").mkdir(parents=True)
    (usb / "idVendor").write_text("1a86\n")
    (sys / "ttyUSB2").mkdir(parents=True)
    (sys / "ttyUSB2/device").symlink_to(usb / "interface")
    assert serial_ports(dev, sys) == [{"port": str(dev / "ttyUSB2"), "candidate": True}]


def test_auto_resolves_again_after_hotplug_and_never_types_during_probe(monkeypatch):
    from deck_vault import serial_keyboard
    ports = [{"port": "/dev/ttyUSB0", "candidate": True}]
    monkeypatch.setattr(serial_keyboard, "serial_ports", lambda: ports)
    connection = FakeConnection()
    opened = []
    def factory(port, baud):
        opened.append(port)
        return connection
    device = SerialKeyboard("auto", connection_factory=factory)
    assert device.probe()["port"] == "/dev/ttyUSB0"
    ports[0]["port"] = "/dev/ttyUSB3"
    assert device.probe()["port"] == "/dev/ttyUSB3"
    assert opened == ["/dev/ttyUSB0", "/dev/ttyUSB3"]
    assert not connection.reports


@pytest.mark.parametrize("ports, message", [
    ([], "No USB"),
    ([{"port": "/dev/ttyACM0", "candidate": False}], "No USB"),
    ([{"port": "/dev/ttyUSB0", "candidate": True},
      {"port": "/dev/ttyUSB1", "candidate": True}], "Multiple USB"),
])
def test_auto_refuses_missing_or_ambiguous_ports_before_opening(monkeypatch, ports, message):
    from deck_vault import serial_keyboard
    monkeypatch.setattr(serial_keyboard, "serial_ports", lambda: ports)
    connection = FakeConnection()
    device = SerialKeyboard("auto", connection_factory=lambda *args: connection)
    with pytest.raises(VaultError, match=message):
        device.probe()
    with pytest.raises(VaultError, match=message):
        device.type_text("a")
    assert not connection.opened


def test_explicit_and_environment_ports_bypass_detection(monkeypatch):
    from deck_vault import serial_keyboard
    monkeypatch.setenv("DECK_VAULT_SERIAL_PORT", "/dev/ttyUSB8")
    def unexpected():
        pytest.fail("Explicit port must not trigger discovery or fallback")
    monkeypatch.setattr(serial_keyboard, "serial_ports", unexpected)
    connection = FakeConnection()
    assert SerialKeyboard(connection_factory=lambda *args: connection).probe()["port"] == "/dev/ttyUSB8"
    assert SerialKeyboard("/dev/ttyUSB4", connection_factory=lambda *args: connection).probe()["port"] == "/dev/ttyUSB4"
    with pytest.raises(VaultError, match="Cannot open"):
        SerialKeyboard("/dev/deck-vault-missing-test-port").probe()
