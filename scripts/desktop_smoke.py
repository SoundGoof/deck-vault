#!/usr/bin/env python3
"""Native Qt/Wayland typing check using an isolated vault and harmless text."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QLabel, QPlainTextEdit, QVBoxLayout, QWidget
from deck_vault.gui import create_application
from deck_vault.service import rpc


def main():
    application = create_application([])
    application.setQuitOnLastWindowClosed(False)
    print('Qt platform:', application.platformName(), flush=True)
    with tempfile.TemporaryDirectory(prefix="deck-vault-smoke-") as temporary:
        directory = Path(temporary)
        os.environ["XDG_RUNTIME_DIR"] = str(directory)
        os.environ["DECK_VAULT_DATA_DIR"] = str(directory / "data")
        agent = subprocess.Popen([sys.executable, "-m", "deck_vault.service"], cwd=ROOT)
        window = None
        try:
            deadline = time.monotonic() + 5
            while not (directory / "deck-vault/agent.sock").exists():
                if time.monotonic() > deadline:
                    raise RuntimeError("Agent did not start")
                time.sleep(0.05)
            rpc("init", password="temporary test master password")
            sample = "DeckVault åäö ÅÄÖ !@#$%^&*()_+-=[]{};:'\",.<>/? \\ € ` ~ ´ ¨"
            rpc("put", name="probe", secret=sample, enter=False)
            assert rpc("list") == [{"name": "probe", "enter": False}]
            window = QWidget()
            window.setWindowTitle("Deck Vault · keyboard test (no real password)")
            window.resize(720, 260)
            layout = QVBoxLayout(window)
            layout.addWidget(QLabel("Approve keyboard access in KDE, then click the text box below.\nThis window receives harmless test text only."))
            field = QPlainTextEdit()
            layout.addWidget(field)
            status = QLabel("Waiting for desktop permission…")
            layout.addWidget(status)
            window.show()
            application.processEvents()
            with ThreadPoolExecutor(max_workers=1) as pool:
                def wait(future):
                    while not future.done():
                        application.processEvents()
                        time.sleep(0.01)
                    application.processEvents()
                    return future.result()
                wait(pool.submit(rpc, "prepare"))
                window.activateWindow()
                field.setFocus()
                status.setText("Click the test text box to continue.")
                deadline = time.monotonic() + 30
                while not (window.isActiveWindow() and field.hasFocus()):
                    application.processEvents()
                    if time.monotonic() > deadline:
                        raise RuntimeError("Test field is not focused; refusing to type")
                    time.sleep(0.01)
                wait(pool.submit(rpc, "type", name="probe"))
                # EIS acknowledgement precedes target-app event processing.
                deadline = time.monotonic() + 0.3
                while time.monotonic() < deadline:
                    application.processEvents()
                    time.sleep(0.005)
                actual = field.toPlainText()
                if actual != sample:
                    raise RuntimeError(f"Keyboard mismatch for harmless sample: {actual!r}")
                wait(pool.submit(rpc, "type", name="probe", enter=True))
                deadline = time.monotonic() + 0.3
                while time.monotonic() < deadline:
                    application.processEvents()
                    time.sleep(0.005)
                assert field.toPlainText() == sample + sample + "\n"
                assert [event['result'] for event in rpc('history')] == ['typed', 'typed']
                rpc("lock")
                assert rpc("status")["locked"]
                print("PASS: native Qt text input, Swedish characters, punctuation, Enter override, lock.", flush=True)
        finally:
            if window:
                window.close()
                window.deleteLater()
                application.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            agent.terminate()
            agent.wait(timeout=5)


if __name__ == "__main__":
    main()
