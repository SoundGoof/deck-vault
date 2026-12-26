"""GUI flow with a fake hardware boundary; no device credentials are created."""
import time

from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QHeaderView, QInputDialog, QLineEdit, QMessageBox, QPlainTextEdit, QScrollArea

from deck_vault import gui
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError
from test_yubikey import Hardware, MASTER


def test_gui_touch_and_pin_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = gui.QApplication.instance() or gui.create_application([])
    app.setQuitOnLastWindowClosed(False)
    vault = Vault(tmp_path / "vault")
    vault.initialize(MASTER)
    agent = Agent(vault)
    hardware = Hardware()
    agent.hardware = hardware
    monkeypatch.setattr(gui, "rpc", lambda command, **fields: agent.dispatch({"command": command, **fields}))
    window = gui.App()
    window.show()
    def settle():
        deadline = time.monotonic() + 5
        while window.busy:
            app.processEvents()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        app.processEvents()
    try:
        settle()
        assert window.name.text() == ""
        window.clear_button.click()
        window.name.setText("password-1")
        window.secret.setText("A test password")
        window.comment.setText("Original comment")
        window.new_button.click()
        settle()
        window.table.selectRow(0)
        assert window.comment.text() == "Original comment"
        assert window.secret.text() == ""
        original = vault.get("password-1")
        window.refresh()
        window.clear_button.click()
        settle()
        assert window.selected_name() is None
        assert window.name.text() == window.secret.text() == window.comment.text() == ""
        assert not window.enter.isChecked()
        assert not window.delete_button.isEnabled()
        assert window.secret.placeholderText() == "Enter a password to save"
        window.name.setText("password-2")
        window.secret.setText("Another test password")
        window.comment.setText("Second entry")
        def failed_new_save(*args, **kwargs):
            raise VaultError("Test new password save failed")
        with monkeypatch.context() as failed_save:
            failed_save.setattr(vault, "put", failed_new_save)
            window.new_button.click()
            settle()
        assert window.secret.text() == "Another test password"
        assert window.comment.text() == "Second entry"
        assert "Test new password save failed" in window.note.text()
        window.new_button.click()
        settle()
        assert window.table.rowCount() == 2
        window.name.setText("unsaved-change")
        window.secret.setText("Unsaved replacement")
        window.comment.setText("Unsaved comment")
        def unexpected_prompt(dialog):
            raise AssertionError("Clear must never show a save prompt")
        with monkeypatch.context() as no_prompt:
            no_prompt.setattr(QMessageBox, "exec", unexpected_prompt)
            window.refresh()
            window.clear_button.click()
            settle()
            assert window.name.text() == window.secret.text() == window.comment.text() == ""
            assert window.editing_name is None
            assert window.selected_name() is None
            window.name.setText("unsaved-new-entry")
            window.secret.setText("Another unsaved draft")
            window.clear_button.click()
            assert window.name.text() == window.secret.text() == ""
        assert [entry["name"] for entry in vault.entries()] == ["password-1", "password-2"]
        assert vault.get("password-1") == original
        assert vault.get("password-2") == {"secret": "Another test password", "enter": False,
                                           "comment": "Second entry"}
        window.table.selectRow(1)
        window.name.setText("renamed-entry")
        assert window.secret.text() == ""
        assert "keep saved password" in window.secret.placeholderText()
        window.save_button.click()
        settle()
        assert window.selected_name() == "renamed-entry"
        assert window.table.rowCount() == 2
        assert [entry["name"] for entry in vault.entries()] == ["password-1", "renamed-entry"]
        assert vault.get("renamed-entry") == {"secret": "Another test password", "enter": False,
                                              "comment": "Second entry"}
        window.name.setText("password-1")
        window.save_button.click()
        settle()
        assert "already exists" in window.note.text()
        assert vault.get("password-1") == original
        assert window.editing_name == "renamed-entry"
        window.name.setText("password-2")
        window.save_button.click()
        settle()
        assert window.selected_name() == "password-2"
        assert vault.get("password-2")["secret"] == "Another test password"
        # A second click on a selected name, empty space, and Escape all deselect.
        # Leave actual empty table space below both rows with wrapped navigation.
        window.resize(420, 850)
        app.processEvents()
        for action in ("name", "empty", "escape"):
            window.table.selectRow(0)
            assert window.selected_name() == "password-1"
            if action == "escape":
                QTest.keyClick(window.table, Qt.Key.Key_Escape)
            else:
                rect = window.table.visualItemRect(window.table.item(0, 0))
                position = rect.center() if action == "name" else QPoint(10, window.table.viewport().height() - 5)
                assert action != "empty" or not window.table.indexAt(position).isValid()
                QTest.mouseClick(window.table.viewport(), Qt.MouseButton.LeftButton, pos=position)
            assert window.selected_name() is None
            assert window.table.currentRow() == -1
            assert window.name.text() == window.secret.text() == window.comment.text() == ""
            assert not window.delete_button.isEnabled()
            assert vault.get("password-1") == original
        window.table.selectRow(0)
        window.comment.setText("Updated comment åäö")
        window.save_button.click()
        settle()
        assert vault.get("password-1")["secret"] == "A test password"
        assert vault.get("password-1")["comment"] == "Updated comment åäö"
        assert window.comment.text() == "Updated comment åäö"
        window.table.selectRow(0)
        assert window.comment.text() == "Updated comment åäö"
        assert not window.table.isColumnHidden(2)
        assert window.table.columnWidth(1) == 32
        assert "Press Enter" in window.table.horizontalHeaderItem(1).toolTip()
        window.resize(760, 650)
        app.processEvents()
        assert not window.table.isColumnHidden(2)
        header = window.table.horizontalHeader()
        assert header.sectionResizeMode(0) == QHeaderView.ResizeMode.Interactive
        header.resizeSection(0, 210)
        assert window.table.columnWidth(0) == 210
        assert not window.table.item(0, 0).flags() & Qt.ItemFlag.ItemIsEditable
        assert not window.table.item(0, 1).flags() & Qt.ItemFlag.ItemIsEditable
        item = window.table.item(0, 2)
        window.table.editItem(item)
        editor = window.table.findChild(QLineEdit)
        assert editor is not None
        editor.setText("Edited directly in the table")
        window.refresh()
        QTest.keyClick(editor, Qt.Key.Key_Return)
        settle()
        assert vault.get("password-1")["comment"] == "Edited directly in the table"
        assert vault.get("password-1")["secret"] == "A test password"
        assert window.comment.text() == "Edited directly in the table"
        assert window.note.text() == "Password settings saved."
        # Rejected edits revert visibly to the last saved comment.
        item.setText("invalid\ncomment")
        settle()
        assert item.text() == "Edited directly in the table"
        assert window.comment.text() == item.text()
        window.resize(360, 650)
        app.processEvents()
        assert not window.table.isColumnHidden(2)
        assert window.comment.text() == "Edited directly in the table"
        checkbox = window.table.item(0, 1)
        assert checkbox.flags() & Qt.ItemFlag.ItemIsUserCheckable
        assert "Press Enter" in checkbox.toolTip()
        rect = window.table.visualItemRect(checkbox)
        window.refresh()
        QTest.mouseClick(window.table.viewport(), Qt.MouseButton.LeftButton,
                         pos=QPoint(rect.left() + 10, rect.center().y()))
        settle()
        assert checkbox.checkState() == Qt.CheckState.Checked
        assert window.enter.isChecked()
        assert vault.get("password-1") == {"secret": "A test password", "enter": True,
                                           "comment": "Edited directly in the table"}
        def failed_table_save(*args, **kwargs):
            raise VaultError("Test checkbox save failed")
        with monkeypatch.context() as failed_save:
            failed_save.setattr(vault, "put", failed_table_save)
            checkbox.setCheckState(Qt.CheckState.Unchecked)
            settle()
        assert checkbox.checkState() == Qt.CheckState.Checked
        assert window.enter.isChecked()
        assert vault.get("password-1")["enter"]
        assert "Test checkbox save failed" in window.note.text()
        # Clicking during the periodic status refresh must still save the setting.
        window.refresh()
        assert window.busy
        window.disable_idle_lock.click()
        settle()
        assert window.disable_idle_lock.isChecked()
        assert not window.timeout.isEnabled()
        assert vault.status()["timeout"] == 0
        assert "auto-lock disabled" in window.note.text()
        window.tabs.setCurrentIndex(2)
        assert window.yubikey_mode.currentData() == "touch"
        prompts = []
        answer = [QInputDialog.DialogCode.Accepted, "setup-pin"]
        def enter_pin(dialog):
            assert dialog.textEchoMode() == QLineEdit.EchoMode.Password
            assert "existing YubiKey FIDO2 PIN" in dialog.labelText()
            assert not window.poll_timer.isActive()
            prompts.append(True)
            dialog.setTextValue(answer[1])
            return answer[0]
        monkeypatch.setattr(QInputDialog, "exec", enter_pin)
        window.enroll_button.click()
        assert not prompts and not hardware.calls  # Master password required first.
        window.enroll_master.setText(MASTER)
        for response, pin in ((QInputDialog.DialogCode.Rejected, ""), (QInputDialog.DialogCode.Accepted, "")):
            answer[:] = [response, pin]
            window.enroll_button.click()
            assert not hardware.calls  # Cancellation/empty input never reaches the key.
            assert window.poll_timer.isActive()
        answer[:] = [QInputDialog.DialogCode.Accepted, "setup-pin"]
        monkeypatch.setattr(window, "confirm_action", lambda *args: True)
        for mode, index in (("touch", 0), ("pin", 1)):
            window.yubikey_mode.setCurrentIndex(index)
            window.enroll_master.setText(MASTER)
            window.enroll_button.click()
            settle()
            assert window.state["yubikey_mode"] == mode
            assert not window.enroll_master.text()
            assert hardware.calls[-1][1]["pin"] == "setup-pin"
            window.lock_button.click()
            settle()
            assert window.state["locked"]
            assert window.comment.text() == ""
            assert not window.yubikey_unlock_button.isHidden()
            assert window.unlock_pin.isHidden() == (mode == "touch")
            if mode == "pin":
                window.unlock_pin.setText("unlock-pin")
            agent.last_unlock_attempt = -10  # No waiting on the production throttle in this UI test.
            window.yubikey_unlock_button.click()
            settle()
            assert not window.state["locked"], window.note.text()
            assert window.name.text() == ""
            window.clear_button.click()
            assert window.disable_idle_lock.isChecked()
            assert not window.timeout.isEnabled()
            assert hardware.calls[-1][1]["pin"] == ("unlock-pin" if mode == "pin" else None)
            assert not window.unlock_pin.text()
            # Removing needs only a confirmation, never the master password.
            asked = []
            monkeypatch.setattr(window, "confirm_action", lambda title, text: asked.append(text) or False)
            window.remove_key_button.click()
            settle()
            assert len(vault.yubikeys) == 1 and "only registered YubiKey" in asked[0]
            monkeypatch.setattr(window, "confirm_action", lambda *args: True)
            # A failure is shown in a dialog, not only in the status line.
            save = vault.save
            def failed_save():
                raise VaultError("Test removal save failed")
            vault.save = failed_save
            window.remove_key_button.click()
            settle()
            vault.save = save
            assert len(vault.yubikeys) == 1
            assert window.alert_box.isVisible() and window.alert_box.text() == window.note.text() == "Test removal save failed"
            window.alert_box.accept()
            assert window.alert_box is None
            assert not window.enroll_master.text()
            window.remove_key_button.click()
            settle()
            assert window.alert_box is None and window.note.text().startswith("Removed")
            assert vault.yubikeys == [] and window.state["yubikeys"] == [] and window.registered_key.count() == 0
            assert not window.remove_key_button.isEnabled()
        window.disable_idle_lock.click()
        settle()
        assert vault.status()["timeout"] == 300
        window.timeout.setValue(600)
        window.refresh()
        window.timeout_button.click()
        settle()
        assert window.timeout.isEnabled()
        assert vault.status()["timeout"] == 600
        def failed_timeout(seconds):
            raise VaultError("Test timeout save failed")
        with monkeypatch.context() as failed_save:
            failed_save.setattr(vault, "set_timeout", failed_timeout)
            window.disable_idle_lock.click()
            settle()
        assert not window.disable_idle_lock.isChecked()
        assert window.timeout.isEnabled()
        assert vault.status()["timeout"] == 600
        assert "Test timeout save failed" in window.note.text()
        window.resize(360, 650)
        window.tabs.setCurrentIndex(3)
        settle()
        assert not window.findChildren(QScrollArea)
        assert window.width() == 360
        window.create_hotp()
        settle()
        assert window.hotp_choice.currentText() == "duo"
        assert "hotp-type duo" in window.hotp_command.text()
        window.hotp_enter.setChecked(True)
        window.reload_hotp()
        settle()
        assert window.hotp_enter.isChecked()  # Status refresh preserves an unsaved edit.
        window.save_hotp_settings()
        settle()
        assert vault.hotp_tokens()[0]["enter"]
        monkeypatch.setattr(window, "hotp_master_prompt", lambda: MASTER)
        window.export_hotp()
        settle()
        text = window.hotp_export_dialog.findChild(QPlainTextEdit)
        assert text.toPlainText() == vault.export_hotp("duo", MASTER)
        assert vault.hotp_tokens()[0]["counter"] == 0
        window.hotp_export_dialog.reject()
        assert text.toPlainText() == ""
        monkeypatch.setattr(window, "confirm_action", lambda *args: True)
        window.resync_hotp()
        settle()
        assert vault.hotp_tokens()[0]["counter"] == 3
        text = window.hotp_export_dialog.findChild(QPlainTextEdit)
        assert len(text.toPlainText().splitlines()) == 3

        class RefreshObserver(QObject):
            def __init__(self):
                super().__init__()
                self.changes = []

            def eventFilter(self, watched, event):
                if event.type() in (QEvent.Type.EnabledChange, QEvent.Type.CursorChange):
                    self.changes.append(event.type())
                return False

        observer = RefreshObserver()
        window.pages.installEventFilter(observer)
        window.installEventFilter(observer)
        # Exercise the same refresh chain as the two-second timer on both tabs.
        for tab, view in ((3, window.hotp_choice), (1, window.history_table)):
            window.tabs.setCurrentIndex(tab)
            settle()
            removed = QSignalSpy(view.model().rowsRemoved)
            reset = QSignalSpy(view.model().modelReset)
            if tab == 1:
                window.history_table.selectRow(0)
            observer.changes.clear()
            for _ in range(3):
                window.refresh()
                settle()
            assert observer.changes == []  # No flashing disabled state or wait cursor.
            assert removed.count() == reset.count() == 0
            if tab == 1:
                assert window.history_table.currentRow() == 0
        window.pages.removeEventFilter(observer)
        window.removeEventFilter(observer)

        vault.resync_hotp("duo")
        window.refresh()
        settle()
        assert window.history_table.rowCount() == 2
        window.tabs.setCurrentIndex(3)
        settle()
        assert window.hotp_counter.text() == "Next counter: 6"
        vault.lock()
        window.refresh()
        window.disable_idle_lock.click()
        settle()
        assert window.pending_timeout is None
        assert window.hotp_export_dialog is None
        assert window.hotp_choice.count() == 0
        assert window.history_table.rowCount() == 0
        vault.unlock(MASTER)
        assert vault.status()["timeout"] == 600
        window.refresh()
        settle()
        window.reload_hotp()
        settle()
        assert window.hotp_choice.count() == 1
        assert window.history_table.rowCount() == 2
        window.close()
        settle()
        assert window.closed and vault.status()["locked"]
    finally:
        window.poll_timer.stop()
        window.pool.shutdown(wait=True, cancel_futures=True)
        window.closed = True
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
