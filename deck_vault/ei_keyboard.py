"""Ordered native Wayland keyboard events through libei (no X11 or clipboard)."""
import ctypes as C
import os
import time

from .keymap import plan_text
from .storage import VaultError


def bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = list(arguments)
    return function


P, U, I = C.c_void_p, C.c_uint32, C.c_int
_ei = C.CDLL("libei.so.1")
_xkb = C.CDLL("libxkbcommon.so.0")
for name, result, arguments in [
    ("ei_new_sender", P, [P]), ("ei_unref", P, [P]),
    ("ei_configure_name", None, [P, C.c_char_p]),
    ("ei_setup_backend_fd", I, [P, I]), ("ei_dispatch", None, [P]),
    ("ei_get_event", P, [P]), ("ei_event_unref", P, [P]),
    ("ei_event_get_type", I, [P]), ("ei_event_get_device", P, [P]),
    ("ei_event_get_seat", P, [P]), ("ei_seat_bind_capabilities", None, [P]),
    ("ei_device_ref", P, [P]), ("ei_device_unref", P, [P]),
    ("ei_device_has_capability", C.c_bool, [P, I]),
    ("ei_device_keyboard_get_keymap", P, [P]),
    ("ei_keymap_get_fd", I, [P]), ("ei_keymap_get_size", C.c_size_t, [P]),
    ("ei_keymap_get_type", I, [P]),
    ("ei_device_start_emulating", None, [P, U]),
    ("ei_device_stop_emulating", None, [P]),
    ("ei_device_keyboard_key", None, [P, U, C.c_bool]),
    ("ei_device_frame", None, [P, C.c_uint64]), ("ei_now", C.c_uint64, [P]),
    ("ei_new_ping", P, [P]), ("ei_ping", None, [P]),
    ("ei_ping_unref", P, [P]), ("ei_ping_get_id", C.c_uint64, [P]),
    ("ei_event_pong_get_ping", P, [P]),
    *[("ei_event_keyboard_get_xkb_" + name, U, [P])
      for name in ("mods_depressed", "mods_latched", "mods_locked", "group")],
]:
    bind(_ei, name, result, *arguments)

for name, result, arguments in [
    ("xkb_context_new", P, [I]), ("xkb_context_unref", None, [P]),
    ("xkb_keymap_new_from_string", P, [P, C.c_char_p, I, I]),
    ("xkb_keymap_unref", None, [P]), ("xkb_keymap_min_keycode", U, [P]),
    ("xkb_keymap_max_keycode", U, [P]),
    ("xkb_state_new", P, [P]), ("xkb_state_unref", None, [P]),
    ("xkb_state_update_mask", U, [P, U, U, U, U, U, U]),
    ("xkb_state_update_key", U, [P, U, I]),
    ("xkb_state_key_get_one_sym", U, [P, U]),
]:
    bind(_xkb, name, result, *arguments)


class NativeKeymap:
    @classmethod
    def from_layout(cls, layout):
        class Names(C.Structure):
            _fields_ = [(name, C.c_char_p) for name in ("rules", "model", "layout", "variant", "options")]
        create = bind(_xkb, "xkb_keymap_new_from_names", P, P, C.POINTER(Names), I)
        context = _xkb.xkb_context_new(0)
        if not context:
            raise VaultError("Cannot initialize the keyboard layout.")
        try:
            pointer = create(context, C.byref(Names(b"evdev", b"pc105", layout.encode(), b"", b"")), 0)
        finally:
            _xkb.xkb_context_unref(context)
        if not pointer:
            raise VaultError("Cannot load the selected USB keyboard layout.")
        result = cls.__new__(cls)
        result.pointer = pointer
        return result

    def __init__(self, text):
        context = _xkb.xkb_context_new(0)
        if not context:
            raise VaultError("Cannot initialize the native keyboard layout.")
        try:
            self.pointer = _xkb.xkb_keymap_new_from_string(context, text, 1, 0)
        finally:
            _xkb.xkb_context_unref(context)
        if not self.pointer:
            raise VaultError("Cannot read the compositor's keyboard layout.")

    def close(self):
        if self.pointer:
            _xkb.xkb_keymap_unref(self.pointer)
            self.pointer = None

    def mapping(self, group, locked, allowed_codes=None):
        codes = range(max(8, _xkb.xkb_keymap_min_keycode(self.pointer)),
                      min(255, _xkb.xkb_keymap_max_keycode(self.pointer)) + 1)
        if allowed_codes is not None:
            codes = [code for code in codes if code - 8 in allowed_codes]
        state = _xkb.xkb_state_new(self.pointer)
        if not state:
            raise VaultError("Cannot initialize keyboard state.")
        try:
            _xkb.xkb_state_update_mask(state, 0, 0, locked, 0, 0, group)
            plain = {_xkb.xkb_state_key_get_one_sym(state, code): code for code in codes}
            shift = plain.get(0xffe1, plain.get(0xffe2))
            altgr = plain.get(0xfe03)
            combinations = [()]
            if shift:
                combinations.append((shift,))
            if altgr:
                combinations.append((altgr,))
            if shift and altgr:
                combinations.append((shift, altgr))
            mapping = {}
            for modifiers in combinations:
                _xkb.xkb_state_update_mask(state, 0, 0, locked, 0, 0, group)
                for code in modifiers:
                    _xkb.xkb_state_update_key(state, code, 1)
                for code in codes:
                    symbol = _xkb.xkb_state_key_get_one_sym(state, code)
                    if symbol:
                        mapping.setdefault(symbol, (code - 8, tuple(m - 8 for m in modifiers)))
                for code in reversed(modifiers):
                    _xkb.xkb_state_update_key(state, code, 0)
            return mapping
        finally:
            _xkb.xkb_state_unref(state)


class EiKeyboard:
    """One private virtual device, with acknowledgement after each input event."""
    def __init__(self, fd):
        self.context = _ei.ei_new_sender(None)
        self.device = None
        self.keymap = None
        self.ready = False
        self.disconnected = False
        self.modifiers = None
        self.modifiers_known = False
        self.pressed = []
        self.pongs = set()
        self.sequence = 0
        if not self.context:
            os.close(fd)
            raise VaultError("Cannot initialize libei.")
        _ei.ei_configure_name(self.context, b"Deck Vault")
        try:
            # libei owns fd from this point onward.
            if _ei.ei_setup_backend_fd(self.context, fd) != 0:
                raise VaultError("Cannot connect to KDE's input service.")
            self.wait_until(lambda: self.ready and self.modifiers is not None, timeout=5)
            self.sync()
        except Exception:
            self.close()
            raise

    def dispatch(self):
        if not self.context:
            return
        _ei.ei_dispatch(self.context)
        while event := _ei.ei_get_event(self.context):
            try:
                kind = _ei.ei_event_get_type(event)
                if kind == 2:  # DISCONNECT
                    self.disconnected = True
                    self.ready = False
                elif kind == 3:  # SEAT_ADDED
                    _ei.ei_seat_bind_capabilities(_ei.ei_event_get_seat(event), I(4), P())
                elif kind == 5:  # DEVICE_ADDED
                    device = _ei.ei_event_get_device(event)
                    if self.device is None and _ei.ei_device_has_capability(device, 4):
                        keymap = _ei.ei_device_keyboard_get_keymap(device)
                        if keymap and _ei.ei_keymap_get_type(keymap) == 1:
                            size = _ei.ei_keymap_get_size(keymap)
                            if size > 8 * 1024 * 1024:
                                raise VaultError("Unexpected keyboard map size.")
                            text = os.pread(_ei.ei_keymap_get_fd(keymap), size, 0)
                            self.keymap = NativeKeymap(text)
                            self.device = _ei.ei_device_ref(device)
                            # New virtual devices start neutral. Some KDE versions
                            # send no initial modifier event until state changes.
                            self.modifiers = (0, 0, 0, 0)
                elif kind in (6, 7):  # DEVICE_REMOVED / DEVICE_PAUSED
                    if _ei.ei_event_get_device(event) == self.device:
                        self.ready = False
                        self.pressed.clear()  # EIS resets paused/removed devices.
                        if kind == 6:
                            self.drop_device()
                elif kind == 8:  # DEVICE_RESUMED
                    if _ei.ei_event_get_device(event) == self.device:
                        self.sequence += 1
                        _ei.ei_device_start_emulating(self.device, self.sequence)
                        self.ready = True
                elif kind == 9:  # KEYBOARD_MODIFIERS
                    if _ei.ei_event_get_device(event) == self.device:
                        self.modifiers_known = True
                        self.modifiers = tuple(getattr(_ei, 'ei_event_keyboard_get_xkb_' + name)(event)
                                               for name in ('mods_depressed', 'mods_latched', 'mods_locked', 'group'))
                elif kind == 90:  # PONG
                    self.pongs.add(_ei.ei_ping_get_id(_ei.ei_event_pong_get_ping(event)))
            finally:
                _ei.ei_event_unref(event)

    def wait_until(self, predicate, timeout=2):
        deadline = time.monotonic() + timeout
        # Dispatch both before checking state and while waiting for acknowledgements.
        while True:
            self.dispatch()
            if self.disconnected:
                raise VaultError("Keyboard session disconnected. Enable keyboard access again.")
            if predicate():
                return
            if time.monotonic() >= deadline:
                raise VaultError("Keyboard service did not acknowledge the request.")
            time.sleep(0.002)

    def sync(self):
        ping = _ei.ei_new_ping(self.context)
        if not ping:
            raise VaultError("Cannot synchronize keyboard input.")
        identifier = _ei.ei_ping_get_id(ping)
        try:
            _ei.ei_ping(ping)
            self.wait_until(lambda: identifier in self.pongs)
            self.pongs.discard(identifier)
        finally:
            _ei.ei_ping_unref(ping)

    def key(self, code, down):
        if not self.ready:
            raise VaultError("Keyboard access was paused. Nothing further was typed.")
        if down:
            self.pressed.append(code)
        _ei.ei_device_keyboard_key(self.device, code, down)
        _ei.ei_device_frame(self.device, _ei.ei_now(self.context))
        self.sync()
        if not down and code in self.pressed:
            self.pressed.remove(code)

    def release_all(self):
        try:
            for code in reversed(self.pressed.copy()):
                self.key(code, False)
        except Exception:
            # Disconnecting the private device makes the compositor release its keys.
            self.close()
            raise

    def type_text(self, text, enter, guard):
        self.dispatch()
        if not self.ready or not self.keymap or self.modifiers is None:
            raise VaultError("Enable keyboard access again before typing.")
        depressed, latched, locked, group = self.modifiers
        if depressed or latched:
            raise VaultError("Release Shift, Ctrl, Alt and AltGr before typing a password.")
        mapping = self.keymap.mapping(group, locked)
        # Preflight unsupported text before even synchronizing modifier state.
        plan_text(text, mapping)
        if not self.modifiers_known:
            # KDE may omit the initial modifier snapshot. A balanced Shift tap on
            # our private device obtains Caps/Num Lock state before any text.
            shift = mapping.get(0xffe1, mapping.get(0xffe2))
            if shift is None:
                raise VaultError("Cannot synchronize keyboard modifier state.")
            try:
                self.key(shift[0], True)
                self.key(shift[0], False)
            finally:
                self.release_all()
            if not self.modifiers_known:
                raise VaultError("KDE did not report keyboard modifier state. Nothing was typed.")
            depressed, latched, locked, group = self.modifiers
            if depressed or latched:
                raise VaultError("Release modifier keys before typing a password.")
            mapping = self.keymap.mapping(group, locked)
        symbols = plan_text(text, mapping)
        if enter:
            if 0xff0d not in mapping:
                raise VaultError("The keyboard layout has no Enter key. Nothing was typed.")
            symbols.append(0xff0d)
        try:
            for symbol in symbols:
                guard()
                self.dispatch()
                if not self.ready or self.modifiers != (0, 0, locked, group):
                    raise VaultError("Keyboard state changed during typing; stopped.")
                code, modifiers = mapping[symbol]
                for modifier in modifiers:
                    self.key(modifier, True)
                self.key(code, True)
                self.key(code, False)
                for modifier in reversed(modifiers):
                    self.key(modifier, False)
        finally:
            self.release_all()

    def drop_device(self):
        if self.keymap:
            self.keymap.close()
            self.keymap = None
        if self.device:
            _ei.ei_device_unref(self.device)
            self.device = None
        self.ready = False
        self.modifiers = None
        self.modifiers_known = False

    def close(self):
        if self.context:
            # Stop/disconnect releases this virtual device's keys on the compositor.
            if self.device and self.ready:
                for code in reversed(self.pressed):
                    _ei.ei_device_keyboard_key(self.device, code, False)
                _ei.ei_device_frame(self.device, _ei.ei_now(self.context))
                _ei.ei_device_stop_emulating(self.device)
                _ei.ei_dispatch(self.context)
            self.pressed.clear()
            self.drop_device()
            _ei.ei_unref(self.context)
            self.context = None
