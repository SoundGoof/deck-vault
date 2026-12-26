"""Wayland input and screen-lock monitoring for KDE and GNOME."""
import time
import uuid

from .storage import VaultError, validate_secret
from .keymap import keysym

BUS = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
INTERFACE = "org.freedesktop.portal.RemoteDesktop"
APP_ID = "local.deck-vault"
REGISTRY = "org.freedesktop.host.portal.Registry"
SCREEN_SAVERS = (
    ("org.freedesktop.ScreenSaver", "/ScreenSaver", "org.freedesktop.ScreenSaver"),
    ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver"),
    ("org.gnome.Shell.ScreenShield", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver"),
)


class Keyboard:
    def __init__(self, on_lock, check_unlocked=lambda: None):
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        # Signals subscribed below are delivered to this thread's context. Inside
        # the app that is the agent's own context, never the GUI's main loop.
        self.context = GLib.MainContext.ref_thread_default()
        # A private connection lets us register our own app identity before any
        # other library uses a portal on the process-wide shared connection.
        self.bus = Gio.DBusConnection.new_for_address_sync(
            Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None),
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None)
        self.portal_registered = False
        self.session = None
        self.eis = None
        self.on_lock = on_lock
        self.check_unlocked = check_unlocked
        self.screen_savers = None
        for name, path, interface in SCREEN_SAVERS:
            self.bus.signal_subscribe(name, interface, "ActiveChanged", path, None,
                                      Gio.DBusSignalFlags.NONE, self.screen_changed)
            self.bus.signal_subscribe(
                "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
                "/org/freedesktop/DBus", name, Gio.DBusSignalFlags.NONE,
                self.screen_saver_owner_changed)
        self.bus.signal_subscribe(
            BUS, "org.freedesktop.portal.Session", "Closed", None, None,
            Gio.DBusSignalFlags.NONE, self.session_closed)
        self.bus.signal_subscribe(
            "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
            "/org/freedesktop/DBus", BUS, Gio.DBusSignalFlags.NONE, self.portal_owner_changed)

    def portal_owner_changed(self, connection, sender, path, interface, signal, parameters, *unused):
        _, old_owner, _ = parameters.unpack()
        if old_owner:
            self.portal_registered = False
            self.session = None
            if self.eis:
                self.eis.close()
                self.eis = None

    def register_app(self):
        if self.portal_registered:
            return
        try:
            self.bus.call_sync(BUS, PATH, REGISTRY, "Register",
                               self.GLib.Variant("(sa{sv})", (APP_ID, {})), None,
                               self.Gio.DBusCallFlags.NONE, 5000, None)
        except self.GLib.Error:
            raise VaultError("Could not identify Deck Vault to the desktop portal. Keyboard access was not requested. Check the Deck Vault desktop launcher and portal service.") from None
        self.portal_registered = True

    def screen_changed(self, connection, sender, path, interface, signal, parameters, *unused):
        if parameters.unpack()[0]:
            self.on_lock()

    def screen_saver_owner_changed(self, connection, sender, path, interface, signal, parameters, *unused):
        # A restarted or disappearing desktop must not leave the vault unlocked.
        self.screen_savers = None
        self.on_lock()

    def session_closed(self, connection, sender, path, interface, signal, parameters, *unused):
        if path == self.session:
            self.session = None
            if self.eis:
                self.eis.close()
                self.eis = None

    @property
    def ready(self):
        return bool(self.session and self.eis and self.eis.ready)

    def pump(self):
        while self.context.pending():
            self.context.iteration(False)
        if self.eis:
            self.eis.dispatch()

    def screen_locked(self):
        try:
            if self.screen_savers is None:
                available = []
                for provider in SCREEN_SAVERS:
                    reply = self.bus.call_sync(
                        "org.freedesktop.DBus", "/org/freedesktop/DBus",
                        "org.freedesktop.DBus", "NameHasOwner",
                        self.GLib.Variant("(s)", (provider[0],)),
                        self.GLib.VariantType.new("(b)"), self.Gio.DBusCallFlags.NONE, 2000, None)
                    if reply.unpack()[0]:
                        available.append(provider)
                if not available:
                    raise VaultError("Cannot check desktop lock state. Typing is disabled.")
                self.screen_savers = available
            states = []
            for name, path, interface in self.screen_savers:
                reply = self.bus.call_sync(
                    name, path, interface, "GetActive", None,
                    self.GLib.VariantType.new("(b)"), self.Gio.DBusCallFlags.NO_AUTO_START, 2000, None)
                states.append(reply.unpack()[0])
            return any(states)
        except self.GLib.Error:
            # Never fall back to an unlocked provider when another one failed.
            self.screen_savers = None
            raise VaultError("Cannot check desktop lock state. Typing is disabled.") from None

    def call(self, method, signature, values):
        return self.bus.call_sync(BUS, PATH, INTERFACE, method,
                                  self.GLib.Variant(signature, values), None,
                                  self.Gio.DBusCallFlags.NONE, 5000, None)

    def request(self, method, signature, values, options):
        token = "deckvault_" + uuid.uuid4().hex
        options["handle_token"] = self.GLib.Variant("s", token)
        sender = self.bus.get_unique_name()[1:].replace(".", "_")
        path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        result = []
        subscription = self.bus.signal_subscribe(
            BUS, "org.freedesktop.portal.Request", "Response", path, None,
            self.Gio.DBusSignalFlags.NONE,
            lambda c, s, p, i, n, parameters, *unused: result.append(parameters.unpack()))
        try:
            self.call(method, signature, (*values, options))
            deadline = time.monotonic() + 90
            while not result and time.monotonic() < deadline:
                self.pump()
                time.sleep(0.01)
            if not result:
                try:
                    self.bus.call_sync(BUS, path, "org.freedesktop.portal.Request", "Close",
                                       None, None, self.Gio.DBusCallFlags.NONE, 2000, None)
                except self.GLib.Error:
                    pass
                raise VaultError("Keyboard permission request timed out.")
            if result[0][0] != 0:
                raise VaultError("Keyboard permission was not granted.")
            return result[0][1]
        finally:
            self.bus.signal_unsubscribe(subscription)

    def prepare(self):
        self.pump()
        if self.screen_locked():
            self.on_lock()
            raise VaultError("Unlock your desktop first.")
        if self.ready:
            return
        self.register_app()
        self.close()
        session = self.request("CreateSession", "(a{sv})", (), {
            "session_handle_token": self.GLib.Variant("s", "vault_" + uuid.uuid4().hex)
        })["session_handle"]
        self.session = session
        try:
            self.request("SelectDevices", "(oa{sv})", (session,), {
                "types": self.GLib.Variant("u", 1)})
            result = self.request("Start", "(osa{sv})", (session, ""), {})
            if not result.get("devices", 0) & 1:
                raise VaultError("Keyboard access was not granted.")
            from .ei_keyboard import EiKeyboard
            result, descriptors = self.bus.call_with_unix_fd_list_sync(
                BUS, PATH, INTERFACE, "ConnectToEIS",
                self.GLib.Variant("(oa{sv})", (session, {})),
                self.GLib.VariantType.new("(h)"), self.Gio.DBusCallFlags.NONE,
                5000, None, None)
            self.eis = EiKeyboard(descriptors.get(result.unpack()[0]))
        except Exception:
            self.close()
            raise

    def close(self):
        if self.eis:
            self.eis.close()
            self.eis = None
        if self.session:
            session, self.session = self.session, None
            try:
                self.bus.call_sync(BUS, session, "org.freedesktop.portal.Session", "Close",
                                   None, None, self.Gio.DBusCallFlags.NONE, 2000, None)
            except self.GLib.Error:
                pass

    def type_text(self, secret, enter=False):
        validate_secret(secret)
        self.pump()
        if not self.ready:
            raise VaultError("Enable keyboard access in the app before typing.")
        if self.screen_locked():
            self.on_lock()
            raise VaultError("Desktop is locked.")
        def guard():
            self.pump()
            self.check_unlocked()
        self.eis.type_text(secret, enter, guard)

