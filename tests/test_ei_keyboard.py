import ctypes as C
from types import SimpleNamespace

import pytest

from deck_vault.ei_keyboard import EiKeyboard, NativeKeymap, _xkb, bind
from deck_vault.keymap import plan_text
from deck_vault.storage import VaultError


@pytest.fixture(scope="module")
def swedish_map():
    class Names(C.Structure):
        _fields_ = [(name, C.c_char_p) for name in ("rules", "model", "layout", "variant", "options")]
    create = bind(_xkb, "xkb_keymap_new_from_names", C.c_void_p, C.c_void_p, C.POINTER(Names), C.c_int)
    serialize = bind(_xkb, "xkb_keymap_get_as_string", C.c_void_p, C.c_void_p, C.c_int)
    libc = C.CDLL(None)
    free = bind(libc, "free", None, C.c_void_p)
    context = _xkb.xkb_context_new(0)
    keymap = create(context, C.byref(Names(None, None, b"se", None, None)), 0)
    assert keymap
    text = serialize(keymap, 1)
    try:
        result = NativeKeymap(C.string_at(text))
    finally:
        free(text)
        _xkb.xkb_keymap_unref(keymap)
        _xkb.xkb_context_unref(context)
    yield result
    result.close()


def test_native_swedish_map_modifiers_and_symbols(swedish_map):
    mapping = swedish_map.mapping(0, 0)
    assert mapping[ord("a")][1] == ()
    assert len(mapping[ord("A")][1]) == 1
    assert len(mapping[0x20ac][1]) == 1
    symbols = plan_text('DeckVault åäö ÅÄÖ !@#$%^&*()_+-=[]{};:\'",.<>/? \\ € ` ~ ´ ¨', mapping)
    assert all(symbol in mapping for symbol in symbols)
    assert symbols.count(0xfe52) == 2


def fake_keyboard():
    keyboard = object.__new__(EiKeyboard)
    keyboard.ready = True
    keyboard.modifiers = (0, 0, 0, 0)
    keyboard.modifiers_known = True
    keyboard.pressed = []
    keyboard.dispatch = lambda: None
    keyboard.keymap = SimpleNamespace(mapping=lambda group, locked: {ord('A'): (30, (42,)), ord('a'): (30, ())})
    return keyboard


def test_keys_released_after_press_acknowledgement_fails():
    keyboard = fake_keyboard()
    events = []
    def key(code, down):
        events.append((code, down))
        if down:
            keyboard.pressed.append(code)
            if code == 30:
                raise VaultError('Lost acknowledgement')
        else:
            keyboard.pressed.remove(code)
    keyboard.key = key
    with pytest.raises(VaultError, match='acknowledgement'):
        keyboard.type_text('A', False, lambda: None)
    assert events == [(42, True), (30, True), (30, False), (42, False)]
    assert keyboard.pressed == []


def test_unmappable_text_and_held_modifiers_send_nothing():
    keyboard = fake_keyboard()
    events = []
    keyboard.key = lambda *args: events.append(args)
    with pytest.raises(VaultError, match='Nothing was typed'):
        keyboard.type_text('a🦊', False, lambda: None)
    keyboard.modifiers = (1, 0, 0, 0)
    with pytest.raises(VaultError, match='Release Shift'):
        keyboard.type_text('a', False, lambda: None)
    assert events == []
