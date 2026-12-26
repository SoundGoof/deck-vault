"""Plan printable symbols and dead-key punctuation before emitting any input."""
import ctypes

from .storage import VaultError

_xkb = ctypes.CDLL("libxkbcommon.so.0")
_xkb.xkb_utf32_to_keysym.argtypes = [ctypes.c_uint32]
_xkb.xkb_utf32_to_keysym.restype = ctypes.c_uint32


def keysym(character):
    return _xkb.xkb_utf32_to_keysym(ord(character))


def plan_text(secret, supported, *, space_dead_keys=()):
    # On Swedish layouts these printable characters exist as dead keys. Repeating
    # the dead key commits the literal accent (space changes diaeresis to a quote).
    dead = {"^": 0xfe52, "`": 0xfe50, "~": 0xfe53, "´": 0xfe51, "¨": 0xfe57}
    result = []
    for character in secret:
        symbol = keysym(character)
        # Prefer explicit composition for spacing accents: native Qt input
        # methods can treat the direct AltGr acute symbol as pending composition.
        if character in "´¨" and dead[character] in supported:
            result.extend((dead[character], dead[character]))
        elif symbol in supported:
            result.append(symbol)
        elif character in dead and dead[character] in supported:
            terminator = 32 if character in space_dead_keys else dead[character]
            if terminator not in supported:
                raise VaultError("This keyboard layout cannot finish an accent. Nothing was typed.")
            result.extend((dead[character], terminator))
        else:
            raise VaultError("This password contains a character unavailable on the active keyboard layout. Nothing was typed.")
    return result
