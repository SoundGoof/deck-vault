"""Desktop detection must never turn a missing or failed lock check into permission."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gi.repository import Gio, GLib

from deck_vault.portal import Keyboard, SCREEN_SAVERS
from deck_vault.storage import VaultError


def keyboard_with_providers(providers):
    keyboard = Keyboard.__new__(Keyboard)
    keyboard.Gio, keyboard.GLib = Gio, GLib
    keyboard.screen_savers = None
    keyboard.on_lock = Mock()
    keyboard.bus = Mock()
    def call(name, path, interface, method, value, *unused):
        if method == "NameHasOwner":
            return GLib.Variant("(b)", (value.unpack()[0] in providers,))
        state = providers[name]
        if isinstance(state, Exception):
            raise state
        return GLib.Variant("(b)", (state,))
    keyboard.bus.call_sync.side_effect = call
    return keyboard


@pytest.mark.parametrize("provider", SCREEN_SAVERS)
def test_kde_and_gnome_lock_and_unlock(provider):
    states = {provider[0]: False}
    keyboard = keyboard_with_providers(states)
    assert not keyboard.screen_locked()
    states[provider[0]] = True
    assert keyboard.screen_locked()
    keyboard.screen_changed(None, None, None, None, None, GLib.Variant("(b)", (True,)))
    keyboard.on_lock.assert_called_once()


def test_missing_or_broken_provider_fails_closed():
    with pytest.raises(VaultError, match="Typing is disabled"):
        keyboard_with_providers({}).screen_locked()
    states = {SCREEN_SAVERS[0][0]: GLib.Error("Lost service"), SCREEN_SAVERS[1][0]: False}
    with pytest.raises(VaultError, match="Typing is disabled"):
        keyboard_with_providers(states).screen_locked()
    states[SCREEN_SAVERS[0][0]] = True
    assert keyboard_with_providers(states).screen_locked()


def test_desktop_restart_locks_and_redetects():
    states = {SCREEN_SAVERS[0][0]: False}
    keyboard = keyboard_with_providers(states)
    assert not keyboard.screen_locked()
    states.clear()
    states[SCREEN_SAVERS[1][0]] = True
    keyboard.screen_saver_owner_changed(None, None, None, None, None,
        SimpleNamespace(unpack=lambda: (SCREEN_SAVERS[0][0], ':1.1', '')))
    keyboard.on_lock.assert_called_once()
    assert keyboard.screen_savers is None
    assert keyboard.screen_locked()
