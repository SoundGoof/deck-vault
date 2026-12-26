#!/usr/bin/env python3
"""Exercise the Qt GUI against an isolated agent; no real passwords or typing."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from PySide6.QtWidgets import QDialogButtonBox, QLineEdit, QScrollArea
from PySide6.QtCore import QEvent, QTimer
from deck_vault.gui import App, create_application
from deck_vault.service import rpc
from deck_vault.storage import VaultError


def main():
    # Connect to Wayland before isolating the agent's runtime/socket directory.
    application = create_application([])
    application.setQuitOnLastWindowClosed(False)
    print('Qt platform:', application.platformName(), flush=True)
    with tempfile.TemporaryDirectory(prefix="deck-vault-gui-") as temporary:
        directory = Path(temporary)
        os.environ["XDG_RUNTIME_DIR"] = str(directory)
        os.environ["DECK_VAULT_DATA_DIR"] = str(directory / "data")
        agent = subprocess.Popen([sys.executable, "-m", "deck_vault.service"], cwd=ROOT)
        window = None
        try:
            deadline = time.monotonic() + 5
            while not (directory / "deck-vault/agent.sock").exists():
                assert time.monotonic() < deadline, "Agent did not start"
                time.sleep(0.02)
            window = App()
            window.show()

            def settle():
                deadline = time.monotonic() + 10
                while window.busy:
                    application.processEvents()
                    assert time.monotonic() < deadline, "GUI operation timed out"
                    time.sleep(0.01)
                application.processEvents()

            settle()
            assert window.master.echoMode() == QLineEdit.EchoMode.Password
            assert window.confirm.echoMode() == QLineEdit.EchoMode.Password
            assert window.unlock_pin.echoMode() == QLineEdit.EchoMode.Password
            assert window.yubikey_mode.currentData() == "touch"
            assert window.yubikey_unlock_button.isHidden()
            window.master.setText("temporary GUI test master")
            window.confirm.setText("mismatch")
            window.auth_button.click()
            assert 'do not match' in window.note.text()
            assert not rpc('status')['initialized']
            window.confirm.setText("temporary GUI test master")
            window.auth_button.click()
            settle()
            assert not window.state["locked"], window.note.text()
            assert window.master.text() == window.confirm.text() == ''
            window.name.setText("password-1")
            window.secret.setText("test GUI password åäö!")
            window.comment.setText("Temporary test comment")
            window.enter.setChecked(True)
            window.new_button.click()
            settle()
            assert rpc("list") == [{"name": "password-1", "enter": True, "comment": "Temporary test comment"}]
            assert window.secret.text() == ""
            try:
                rpc('type', name='password-1')
                raise AssertionError('Typing must require keyboard permission')
            except VaultError:
                pass
            window.tabs.setCurrentIndex(1)
            settle()
            assert window.history_table.rowCount() == 1
            assert window.history_table.item(0, 1).text() == 'password-1'
            assert window.history_table.item(0, 2).text().startswith('Failed')
            window.tabs.setCurrentIndex(0)
            window.table.selectRow(0)
            assert window.name.text() == 'password-1'
            assert window.comment.text() == 'Temporary test comment'
            assert window.enter.isChecked()
            window.timeout.setValue(600)
            window.timeout_button.click()
            settle()
            assert rpc('status')['timeout'] == 600
            window.resize(360, 650)
            application.processEvents()
            window.grab().save('/tmp/deck-vault-comments-preview.png')
            assert not window.table.isColumnHidden(2)
            assert window.table.columnWidth(1) == 32
            window.resize(760, 650)
            application.processEvents()
            assert not window.table.isColumnHidden(2)
            assert window.table.item(0, 2).text() == 'Temporary test comment'
            window.grab().save('/tmp/deck-vault-wide-comments-preview.png')
            window.resize(360, 650)
            window.tabs.setCurrentIndex(3)
            settle()
            window.create_hotp()
            settle()
            assert window.hotp_choice.currentText() == 'duo'
            assert rpc('hotp-list')[0]['counter'] == 0
            assert window.width() == 360
            assert not window.findChildren(QScrollArea)
            window.grab().save('/tmp/deck-vault-qt-preview.png')
            window.tabs.setCurrentIndex(0)
            for number in range(2, 6):
                window.name.setText(f"Account {number}")
                window.secret.setText(f"Temporary test password {number}")
                window.new_button.click()
                settle()
            assert window.table.rowCount() == 5
            window.tabs.setCurrentIndex(4)
            settle()
            window.button_choices[0].setCurrentIndex(window.button_choices[0].findData("Account 5"))
            assert len(window.button_choices) == 5
            window.button_choices[4].setCurrentIndex(window.button_choices[4].findData("Account 4"))
            window.save_buttons_button.click()
            settle()
            assert rpc("buttons")["assignments"]["1"] == "Account 5"
            time.sleep(1)
            window.poll_timer.stop()
            window.tabs.setCurrentIndex(5)
            def change_master():
                dialog = window.master_dialog
                fields = {field.accessibleName(): field for field in dialog.findChildren(QLineEdit)}
                fields["Current password"].setText("temporary GUI test master")
                fields["New password"].setText("changed GUI test master")
                fields["Confirm new password"].setText("changed GUI test master")
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
            QTimer.singleShot(0, change_master)
            window.change_master_button.click()
            settle()
            assert window.state["locked"], window.note.text()
            assert window.master_dialog is None
            time.sleep(1)
            window.master.setText("changed GUI test master")
            window.auth_button.click()
            settle()
            assert not window.state["locked"], window.note.text()
            assert window.table.rowCount() == 5
            assert rpc("buttons")["assignments"]["1"] == "Account 5"
            assert rpc("buttons")["assignments"]["5"] == "Account 4"
            window.tabs.setCurrentIndex(4)
            settle()
            assert window.width() == 360
            window.grab().save('/tmp/deck-vault-buttons-preview.png')
            window.tabs.setCurrentIndex(0)
            window.reload_entries(select_name="Account 5")
            settle()
            window.typing_backend.setCurrentIndex(window.typing_backend.findData("serial"))
            window.serial_layout.setCurrentIndex(window.serial_layout.findData("us"))
            window.save_button.click()
            settle()
            assert window.typing_backend.currentData() == "serial"
            assert window.serial_layout.currentData() == "us"
            assert window.width() == 360
            assert window.table.item(window.table.currentRow(), 3).text() == "USB"
            assert "US English" in window.table.item(window.table.currentRow(), 3).toolTip()
            window.grab().save('/tmp/deck-vault-serial-settings.png')
            window.lock_button.click()
            settle()
            assert window.state["locked"]
            assert window.table.rowCount() == 0
            assert window.history_table.rowCount() == 0
            assert window.confirm.isHidden()
            time.sleep(1)  # Agent rate-limits master-password attempts.
            window.master.setText("temporary GUI test master")
            window.auth_button.click()
            settle()
            assert window.state["locked"] and "Wrong master" in window.note.text()
            time.sleep(1)
            window.master.setText("changed GUI test master")
            window.auth_button.click()
            settle()
            assert not window.state["locked"], window.note.text()
            assert window.table.rowCount() == 5
            assert rpc("buttons")["assignments"]["1"] == "Account 5"
            # Closing during an active request must still lock before exit.
            window.refresh()
            window.close()
            settle()
            assert window.closed
            assert rpc("status")["locked"]
            print("PASS: Qt create five passwords, assignments, selection, timeout, input clearing, master-password change, lock/unlock, close during request.")
        finally:
            if window and not window.closed:
                window.poll_timer.stop()
                window.pool.shutdown(wait=True, cancel_futures=True)
                window.closed = True
                window.close()
            if window:
                window.deleteLater()
                application.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            agent.terminate()
            agent.wait(timeout=5)


if __name__ == "__main__":
    main()
