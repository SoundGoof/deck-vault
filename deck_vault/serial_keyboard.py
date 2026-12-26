"""CH9329 command-mode UART keyboard. No clipboard, shell or desktop injection.

Protocol: WCH CH9329 Serial Communication Protocol, CMD_GET_INFO (01) and
CMD_SEND_KB_GENERAL_DATA (02). Only these two commands are ever transmitted.
https://www.wch.cn/uploads/file/20190508/1557278355473027.pdf
"""
import fcntl
import os
from pathlib import Path
import select
import stat
import termios
import time
import tty

from .keymap import plan_text
from .storage import VaultError, validate_secret, SERIAL_LAYOUTS


def serial_ports(dev_root=Path("/dev"), sys_root=Path("/sys/class/tty")):
    """List ports without opening them; prefer persistent aliases and deduplicate."""
    ports = {}
    paths = sorted((dev_root / "serial/by-id").glob("*"))
    paths += sorted((dev_root / "serial/by-path").glob("*"))
    paths += sorted(dev_root.glob("ttyUSB*")) + sorted(dev_root.glob("ttyACM*"))
    for path in paths:
        if not path.exists():
            continue
        target = path.resolve()
        candidate = "ch9329" in path.name.lower() or path.name.startswith("usb-1a86_USB_Serial")
        device = (sys_root / target.name / "device").resolve()
        for parent in (device, *device.parents):
            try:
                if (parent / "idVendor").read_text().strip().lower() == "1a86":
                    candidate = True
                    break
            except OSError:
                pass
        if target in ports:
            ports[target]["candidate"] |= candidate
        else:
            ports[target] = {"port": str(path), "candidate": candidate}
    return list(ports.values())


def resolve_port(port):
    if port and port != "auto":
        return port
    candidates = [item["port"] for item in serial_ports() if item["candidate"]]
    if not candidates:
        raise VaultError("No USB keyboard adapter detected. Select its port in Settings or use serial-port PATH.")
    if len(candidates) > 1:
        raise VaultError("Multiple USB keyboard adapters detected. Select a port in Settings or use serial-port PATH.")
    return candidates[0]


RELEASE = bytes(8)
# USB HID keyboard usages -> Linux evdev codes (standard PC105 positions).
_LETTERS = (30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50,
            49, 24, 25, 16, 19, 31, 20, 22, 47, 17, 45, 21, 44)
EVDEV_TO_HID = {code: usage for usage, code in enumerate(_LETTERS, 4)}
EVDEV_TO_HID.update({code: usage for usage, code in enumerate(range(2, 12), 0x1e)})
EVDEV_TO_HID.update({28: 0x28, 57: 0x2c, 12: 0x2d, 13: 0x2e, 26: 0x2f,
                     27: 0x30, 43: 0x31, 39: 0x33, 40: 0x34, 41: 0x35,
                     51: 0x36, 52: 0x37, 53: 0x38, 86: 0x64})
MODIFIERS = {42: 0x02, 54: 0x20, 100: 0x40}  # Shift and right Alt only.


def reports_for_text(text, enter=False, layout="se"):
    validate_secret(text)
    if type(enter) is not bool or not isinstance(layout, str) or layout not in SERIAL_LAYOUTS:
        raise VaultError("Invalid USB keyboard layout or Enter setting.")
    from .ei_keyboard import NativeKeymap
    keymap = NativeKeymap.from_layout(layout)
    try:
        mapping = {symbol: (code, modifiers) for symbol, (code, modifiers) in keymap.mapping(0, 0, EVDEV_TO_HID.keys() | MODIFIERS.keys()).items()
                   if code in EVDEV_TO_HID and all(mod in MODIFIERS for mod in modifiers)}
        # Commit a Swedish caret with an unmodified Space, as on a physical
        # keyboard. Repeating the accent can leave composition pending in a
        # remote console/guest and change the next password character.
        symbols = plan_text(text, mapping, space_dead_keys={"^"})
        if enter:
            symbols.append(0xff0d)
        if len(symbols) > 500:
            raise VaultError("USB typing supports at most 500 key presses per password, including accents and Enter. Nothing was typed.")
        result = []
        for symbol in symbols:
            code, modifiers = mapping[symbol]
            mask = 0
            for mod in modifiers:
                mask |= MODIFIERS[mod]
            result.append(bytes([mask, 0, EVDEV_TO_HID[code], 0, 0, 0, 0, 0]))
        return result
    finally:
        keymap.close()


def frame(command, data=b""):
    body = bytes([0x57, 0xab, 0, command, len(data)]) + data
    return body + bytes([sum(body) & 255])


class SerialConnection:
    def __init__(self, port, baud=9600):
        self.port, self.baud = port, baud
        self.fd = None
        self.original = None
        self.exclusive = False

    def __enter__(self):
        try:
            self.fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            if not stat.S_ISCHR(os.fstat(self.fd).st_mode) or not os.isatty(self.fd):
                raise VaultError("USB keyboard port is not a serial terminal.")
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.ioctl(self.fd, termios.TIOCEXCL)
            self.exclusive = True
            self.original = termios.tcgetattr(self.fd)
            tty.setraw(self.fd, termios.TCSANOW)
            attrs = termios.tcgetattr(self.fd)
            attrs[2] |= termios.CLOCAL | termios.CREAD
            attrs[2] &= ~(termios.CRTSCTS | termios.HUPCL)
            attrs[4] = attrs[5] = {9600: termios.B9600, 115200: termios.B115200}[self.baud]
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            termios.tcflush(self.fd, termios.TCIOFLUSH)
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise VaultError("Cannot open the USB keyboard serial port. Check connection, permissions and whether another app is using it.") from None

    def __exit__(self, *unused):
        if self.fd is not None:
            try:
                if self.original is not None:
                    termios.tcsetattr(self.fd, termios.TCSANOW, self.original)
            except (OSError, termios.error):
                pass
            try:
                if self.exclusive:
                    fcntl.ioctl(self.fd, termios.TIOCNXCL)
            except OSError:
                pass
            finally:
                os.close(self.fd)
                self.fd = None

    def request(self, command, data=b"", guard=lambda: None, timeout=1):
        deadline = time.monotonic() + timeout

        def wait(read=False):
            guard()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VaultError("USB keyboard did not acknowledge the command; typing stopped and may be partial.")
            ready = select.select([self.fd] if read else [], [] if read else [self.fd], [], min(.02, remaining))
            guard()
            return bool(ready[0] if read else ready[1])

        try:
            outgoing = frame(command, data)
            offset = 0
            while offset < len(outgoing):
                if wait():
                    try:
                        count = os.write(self.fd, outgoing[offset:])
                    except BlockingIOError:
                        continue
                    if not count:
                        raise OSError("Serial write failed")
                    offset += count
            incoming = bytearray()
            while True:
                if not wait(read=True):
                    continue
                try:
                    chunk = os.read(self.fd, 64)
                except BlockingIOError:
                    continue
                if not chunk:
                    raise OSError("Serial disconnected")
                incoming.extend(chunk)
                if len(incoming) >= 2 and incoming[:2] != b"\x57\xab":
                    raise VaultError("Invalid USB keyboard response. Typing stopped.")
                if len(incoming) < 5:
                    continue
                length = incoming[4] + 6
                if length > 64 or len(incoming) > length:
                    raise VaultError("Invalid USB keyboard response length. Typing stopped.")
                if len(incoming) < length:
                    continue
                if incoming[2] != 0 or incoming[3] != (command | 0x80) or (sum(incoming[:-1]) & 255) != incoming[-1]:
                    raise VaultError("Invalid USB keyboard acknowledgement. Typing stopped.")
                payload = bytes(incoming[5:-1])
                if command == 2 and payload != b"\x00":
                    raise VaultError("USB keyboard rejected the key report. Typing stopped.")
                return payload
        except OSError:
            raise VaultError("USB keyboard disconnected or serial I/O failed; typing may be partial.") from None

    def info(self, guard=lambda: None):
        data = self.request(1, guard=guard)
        if len(data) != 8:
            raise VaultError("Unexpected CH9329 information response.")
        return {"version": data[0], "connected": data[1] == 1, "caps_lock": bool(data[2] & 2)}

    def release(self):
        # Never repeat a key-down report after a lost acknowledgement. Only an
        # all-keys-up report may be sent during cleanup, even after vault lock.
        try:
            termios.tcflush(self.fd, termios.TCIFLUSH)
            self.request(2, RELEASE, timeout=.5)
        except (OSError, termios.error, VaultError):
            pass


class SerialKeyboard:
    def __init__(self, port=None, baud=None, connection_factory=SerialConnection):
        self.port = port or os.environ.get("DECK_VAULT_SERIAL_PORT", "auto")
        try:
            self.baud = int(baud or os.environ.get("DECK_VAULT_SERIAL_BAUD", "9600"))
        except ValueError:
            raise VaultError("USB serial baud rate must be 9600 or 115200.") from None
        if self.baud not in (9600, 115200):
            raise VaultError("USB serial baud rate must be 9600 or 115200.")
        self.connection_factory = connection_factory

    def probe(self, guard=lambda: None):
        guard()
        port = resolve_port(self.port)
        with self.connection_factory(port, self.baud) as connection:
            return {"port": port, "baud": self.baud, **connection.info(guard)}

    def type_text(self, text, enter=False, layout="se", guard=lambda: None):
        reports = reports_for_text(text, enter, layout)  # Complete preflight before any device writes.
        guard()
        deadline = time.monotonic() + 75

        def checked():
            guard()
            if time.monotonic() > deadline:
                raise VaultError("USB typing timed out; stopped. Input may be partial.")

        port = resolve_port(self.port)
        with self.connection_factory(port, self.baud) as connection:
            attempted = False
            try:
                for report in reports:
                    info = connection.info(checked)
                    if not info["connected"]:
                        raise VaultError("USB keyboard is not connected to the receiving computer.")
                    if info["caps_lock"]:
                        raise VaultError("Turn Caps Lock off on the receiving computer before USB typing.")
                    checked()
                    attempted = True
                    connection.request(2, report, checked)
                    connection.request(2, RELEASE, checked)
            finally:
                if attempted:
                    connection.release()
