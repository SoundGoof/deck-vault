#!/usr/bin/env python3
"""CH9329 typing check in a dedicated Qt field; never reads a real vault."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from threading import Event
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QLabel, QPlainTextEdit, QVBoxLayout, QWidget
from deck_vault.gui import create_application
from deck_vault.portal import Keyboard
from deck_vault.serial_keyboard import SerialKeyboard
from deck_vault.storage import VaultError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--layout", choices=("se", "us"), default="se")
    parser.add_argument("--port", help="USB serial device path, or auto; defaults to environment/autodetection")
    args = parser.parse_args()
    app = create_application([])
    app.setQuitOnLastWindowClosed(False)
    window = QWidget()
    window.setWindowTitle("Deck Vault — USB keyboard test (harmless text only)")
    window.resize(800, 250)
    layout = QVBoxLayout(window)
    layout.addWidget(QLabel("Testing the CH9329 adapter. Only this text box may receive test characters.\nClick here if needed; switching windows stops the test."))
    field = QPlainTextEdit()
    layout.addWidget(field)
    stop = Event()

    class FocusGuard(QObject):
        armed = False
        def eventFilter(self, watched, event):
            if self.armed and event.type() in (QEvent.Type.WindowDeactivate, QEvent.Type.FocusOut, QEvent.Type.Close):
                stop.set()
            return False

    observer = FocusGuard(window)
    window.installEventFilter(observer)
    field.installEventFilter(observer)
    sample = "DeckVault " + ("åäö ÅÄÖ " if args.layout == "se" else "") + "!@#$%^&*()_+-=[]{};:'\",.<>/? \\ ` ~"
    if args.layout == "se":
        sample += " € ´ ¨"
    try:
        window.show()
        window.activateWindow()
        field.setFocus()
        deadline = time.monotonic() + 30
        while not (window.isActiveWindow() and field.hasFocus()):
            app.processEvents()
            if time.monotonic() > deadline:
                raise VaultError("Test field was not focused; nothing typed.")
            time.sleep(.01)
        if app.keyboardModifiers() != Qt.KeyboardModifier.NoModifier:
            raise VaultError("Release held modifier keys before the test.")
        observer.armed = True

        def run():
            desktop = Keyboard(stop.set)
            try:
                if desktop.screen_locked():
                    raise VaultError("Desktop locked; nothing typed.")
                def guard():
                    desktop.pump()
                    if stop.is_set():
                        raise VaultError("Test window lost focus or desktop locked; typing stopped.")
                SerialKeyboard(port=args.port).type_text(sample, True, args.layout, guard)
            finally:
                desktop.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run)
            while not future.done():
                app.processEvents()
                time.sleep(.005)
            future.result()
        deadline = time.monotonic() + .3
        while time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        actual = field.toPlainText()
        if actual != sample + "\n":
            raise RuntimeError(f"Harmless sample mismatch: {actual!r}")
        window.grab().save("/tmp/deck-vault-serial-test.png")
        print(f"PASS: physical CH9329, {args.layout} layout, punctuation, case, Enter and key release.")
    finally:
        observer.armed = False
        stop.set()
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == "__main__":
    main()
