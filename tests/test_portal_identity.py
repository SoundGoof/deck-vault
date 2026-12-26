from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gi.repository import Gio, GLib

from deck_vault.portal import APP_ID, BUS, PATH, REGISTRY, Keyboard
from deck_vault.storage import VaultError


@pytest.fixture
def keyboard():
    keyboard = Keyboard.__new__(Keyboard)
    keyboard.Gio, keyboard.GLib = Gio, GLib
    keyboard.bus = Mock()
    keyboard.portal_registered = False
    keyboard.session = None
    keyboard.eis = None
    keyboard.pump = lambda: None
    keyboard.screen_locked = lambda: False
    return keyboard


def test_registers_own_identity_once_before_requesting_input(keyboard):
    calls = []
    keyboard.bus.call_sync.side_effect = lambda *args: calls.append(('register', args))
    def request(*args):
        calls.append(('request', args))
        raise VaultError('Stop test before opening a session')
    keyboard.request = request
    for _ in range(2):
        with pytest.raises(VaultError, match='Stop test'):
            keyboard.prepare()
    assert [kind for kind, _ in calls] == ['register', 'request', 'request']
    args = calls[0][1]
    assert args[:4] == (BUS, PATH, REGISTRY, 'Register')
    assert args[4].unpack() == (APP_ID, {})


def test_identity_failure_never_requests_keyboard_permission(keyboard):
    keyboard.bus.call_sync.side_effect = GLib.Error('Registration failed')
    keyboard.request = Mock()
    with pytest.raises(VaultError, match='Keyboard access was not requested'):
        keyboard.prepare()
    assert not keyboard.portal_registered
    keyboard.request.assert_not_called()


def test_portal_restart_clears_session_and_allows_reregistration(keyboard):
    keyboard.register_app()
    keyboard.portal_owner_changed(None, None, None, None, None,
                                  SimpleNamespace(unpack=lambda: (BUS, '', ':1.2')))
    assert keyboard.portal_registered  # Initial activation must not undo registration.
    keyboard.session = '/test-session'
    keyboard.eis = eis = Mock()
    keyboard.portal_owner_changed(None, None, None, None, None,
                                  SimpleNamespace(unpack=lambda: (BUS, ':1.2', '')))
    assert not keyboard.portal_registered and keyboard.session is None and keyboard.eis is None
    eis.close.assert_called_once()
    keyboard.register_app()
    assert keyboard.bus.call_sync.call_count == 2
