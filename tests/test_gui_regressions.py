"""Editor and locking races, using only a temporary vault and fake RPC transport."""
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtWidgets import QMessageBox

from deck_vault import gui
from deck_vault.service import Agent
from deck_vault.storage import Vault, VaultError


@pytest.fixture
def editor(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = gui.QApplication.instance() or gui.create_application([])
    app.setQuitOnLastWindowClosed(False)
    vault = Vault(tmp_path / "vault")
    vault.initialize("temporary regression test master")
    vault.put("saved-entry", "temporary test secret", True, "Saved comment")
    agent = Agent(vault)
    calls, gates = [], []
    control = SimpleNamespace(command=None, fail=False)

    def rpc(command, **fields):
        calls.append(command)
        if command == control.command:
            control.command = None
            control.started.set()
            assert control.release.wait(10), "Test did not release RPC"
            if control.fail:
                raise VaultError("Simulated background failure")
        return agent.dispatch({"command": command, **fields})

    monkeypatch.setattr(gui, "rpc", rpc)
    window = gui.App()
    window.poll_timer.stop()
    window.show()
    monkeypatch.setattr(window, "confirm_action", lambda *args: True)

    def wait_until(predicate):
        deadline = time.monotonic() + 8
        while not predicate():
            app.processEvents()
            assert time.monotonic() < deadline, "GUI did not settle"
            time.sleep(0.005)
        app.processEvents()

    def settle():
        wait_until(lambda: not window.busy)

    def hold(command, fail=False):
        control.command, control.fail = command, fail
        control.started, control.release = threading.Event(), threading.Event()
        gates.append(control.release)
        return control.started, control.release

    settle()
    try:
        yield SimpleNamespace(window=window, vault=vault, agent=agent, calls=calls,
                              hold=hold, wait=wait_until, settle=settle)
    finally:
        for gate in gates:
            gate.set()
        window.pool.shutdown(wait=True, cancel_futures=True)
        window.poll_timer.stop()
        window.completion_timer.stop()
        window.clear_password_fields()
        window.closed = True
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("hide", ["timeout", "button", "clear"])
def test_show_saved_password_in_field_clears_without_editing(editor, hide):
    window = editor.window
    window.table.selectRow(0)
    revision = window.editor_revision
    window.show_secret_button.click()
    editor.settle()
    field = window.secret
    assert field.text() == "temporary test secret"
    assert field.isReadOnly()
    assert field.echoMode() == gui.QLineEdit.EchoMode.Normal
    assert window.show_secret_button.text() == "Hide"
    assert window.reveal_timer.interval() == 10000
    assert window.editor_revision == revision
    assert editor.vault.history()[0]["result"] == "retrieved-for-show"
    if hide == "timeout":
        window.reveal_timer.start(1)
        editor.wait(lambda: not window.revealed_saved)
    elif hide == "button":
        window.show_secret_button.click()
    else:
        window.clear_form()
    assert field.text() == ""
    assert not field.isReadOnly()
    assert field.echoMode() == gui.QLineEdit.EchoMode.Password
    assert window.show_secret_button.text() == "Show"


def test_saving_revealed_password_does_not_replace_it(editor, monkeypatch):
    window = editor.window
    window.table.selectRow(0)
    window.show_secret_button.click()
    editor.settle()
    def unexpected_prompt(*args):
        pytest.fail("Revealing must not request password replacement")
    monkeypatch.setattr(window, "confirm_action", unexpected_prompt)
    window.save_button.click()
    editor.settle()
    assert editor.vault.get("saved-entry")["secret"] == "temporary test secret"
    assert window.secret.text() == ""
    assert not window.revealed_saved


def test_show_draft_hides_without_discarding_it(editor):
    window = editor.window
    window.secret.setText("unsaved secret")
    window.show_secret_button.click()
    assert window.secret.echoMode() == gui.QLineEdit.EchoMode.Normal
    assert not window.secret.isReadOnly()
    window.reveal_timer.start(1)
    editor.wait(lambda: window.secret.echoMode() == gui.QLineEdit.EchoMode.Password)
    assert window.secret.text() == "unsaved secret"
    assert editor.vault.history() == []


def test_copy_revealed_password_still_logs_retrieval(editor):
    window = editor.window
    window.table.selectRow(0)
    window.show_secret_button.click()
    editor.settle()
    window.copy_secret_button.click()
    editor.settle()
    assert gui.QApplication.clipboard().text() == "temporary test secret"
    assert [e["result"] for e in editor.vault.history()] == ["retrieved-for-copy", "retrieved-for-show"]


def test_table_copy_uses_its_row_without_overwriting_draft(editor):
    window = editor.window
    window.name.setText("Unsaved entry")
    window.secret.setText("unsaved draft")
    window.table.cellWidget(0, 4).click()
    editor.settle()
    assert gui.QApplication.clipboard().text() == "temporary test secret"
    assert window.name.text() == "Unsaved entry"
    assert window.secret.text() == "unsaved draft"
    assert window.selected_name() is None
    assert editor.vault.history()[0]["result"] == "retrieved-for-copy"
    assert window.table.horizontalHeader().visualIndex(1) == 4
    assert window.table.columnWidth(4) == 32
    window.clipboard_timer.timeout.emit()
    assert gui.QApplication.clipboard().text() == ""


def test_copy_draft_and_preserve_later_clipboard_content(editor):
    window = editor.window
    window.secret.setText("draft to copy")
    window.copy_secret_button.click()
    assert gui.QApplication.clipboard().text() == "draft to copy"
    assert editor.vault.history() == []
    gui.QApplication.clipboard().setText("something copied later")
    window.clear_copied_password()
    assert gui.QApplication.clipboard().text() == "something copied later"
    gui.QApplication.clipboard().clear()


def test_copy_cleanup_clears_synced_primary_selection_only_if_owned(editor, monkeypatch):
    window = editor.window
    token = b"temporary-copy-token"
    copied = gui.QMimeData()
    copied.setText("temporary secret")
    copied.setData(gui.CLIPBOARD_MARKER, token)
    other = gui.QMimeData()
    other.setText("new clipboard content")
    selection = gui.QClipboard.Mode.Selection
    clipboard = gui.QClipboard.Mode.Clipboard
    buffers = {selection: copied, clipboard: other}
    cleared = []
    fake = SimpleNamespace(supportsSelection=lambda: True, mimeData=buffers.get, clear=cleared.append)
    monkeypatch.setattr(gui.QApplication, "clipboard", lambda: fake)
    window.clipboard_token = token
    window.clear_copied_password()
    assert cleared == [selection]
    assert window.clipboard_token is None


def test_lock_removes_displayed_and_copied_password(editor):
    window = editor.window
    window.table.selectRow(0)
    window.copy_secret_button.click()
    editor.settle()
    window.show_secret_button.click()
    editor.settle()
    assert window.revealed_saved
    editor.vault.lock()
    window.refresh()
    editor.settle()
    assert not window.revealed_saved
    assert window.secret.text() == ""
    assert window.secret.echoMode() == gui.QLineEdit.EchoMode.Password
    assert gui.QApplication.clipboard().text() == ""


@pytest.mark.parametrize("cancel", [False, True])
def test_copy_waits_for_background_refresh_and_edit_cancels_it(editor, cancel):
    window = editor.window
    started, release = editor.hold("status")
    window.refresh()
    editor.wait(started.is_set)
    window.table.cellWidget(0, 4).click()
    assert window.pending_secret_action is not None
    if cancel:
        window.name.setText("New draft")
    release.set()
    editor.settle()
    assert ("get-secret" in editor.calls) == (not cancel)
    if not cancel:
        assert gui.QApplication.clipboard().text() == "temporary test secret"


@pytest.mark.parametrize("purpose", ["show", "copy"])
def test_lock_while_retrieving_does_not_expose_password(editor, purpose):
    window = editor.window
    window.table.selectRow(0)
    started, release = editor.hold("get-secret")
    window.access_password(purpose)
    editor.wait(started.is_set)
    window.work("lock", lambda _: window.refresh())
    release.set()
    editor.settle()
    assert window.state["locked"]
    assert not window.revealed_saved
    assert window.secret.text() == ""
    assert gui.QApplication.clipboard().text() == ""


def test_settings_show_the_running_version(editor):
    from deck_vault.paths import version
    assert editor.window.version_label.text() == f"Deck Vault version {version()}"
    assert version() != "unknown"


def test_repeat_block_is_shown_and_saved(editor):
    window = editor.window
    assert window.repeat_block.value() == 2
    window.repeat_block.setValue(1.5)
    window.repeat_block_button.click()
    editor.settle()
    assert editor.vault.repeat_block() == window.state["repeat_block"] == 1.5
    window.repeat_block.setValue(0)
    assert window.repeat_block.text() == "Off"
    window.repeat_block_button.click()
    editor.settle()
    assert editor.vault.repeat_block() == 0
    assert window.note.text() == "Repeat block is off."
    editor.vault.set_repeat_block(4)
    window.refresh()
    editor.settle()
    assert window.repeat_block.value() == 4
    # A setting chosen while another request runs is saved when that request ends, unless the vault locks first.
    started, release = editor.hold("status")
    window.refresh()
    editor.wait(started.is_set)
    window.repeat_block.setValue(7)
    window.repeat_block_button.click()
    assert window.pending_repeat_block == 7
    release.set()
    editor.settle()
    assert editor.vault.repeat_block() == 7


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("close", [False, True])
def test_lock_during_background_request(editor, fail, close):
    window = editor.window
    started, release = editor.hold("status", fail=fail)
    editor.calls.clear()
    window.refresh()
    editor.wait(started.is_set)
    window.table.item(0, 2).setText("Queued comment")
    window.disable_idle_lock.click()
    assert window.pending_table_edits and window.pending_timeout == 0
    window.lock_button.click()
    assert window.pending_lock is not None
    assert not window.pages.isEnabled()
    if close:
        window.close()
    release.set()
    editor.settle()
    assert editor.vault.status()["locked"]
    assert editor.calls[:2] == ["status", "lock"]
    assert "put" not in editor.calls and "timeout" not in editor.calls
    assert window.pending_lock is None
    if close:
        assert window.closed
    else:
        assert window.state["locked"]
        assert window.table.rowCount() == 0


@pytest.mark.parametrize("change", ["new", "edit", "selection", "deselect"])
def test_save_refresh_preserves_newer_editor_state(editor, change):
    window = editor.window
    window.table.selectRow(0)
    window.comment.setText("Saved update")
    started, release = editor.hold("list")
    window.save_button.click()
    editor.wait(started.is_set)
    assert window.pages.isEnabled()
    if change == "new":
        window.clear_button.click()
        window.name.setText("new-entry")
        window.secret.setText("new draft secret")
        window.comment.setText("New draft comment")
    elif change == "edit":
        window.name.setText("renamed-entry")
        window.secret.setText("replacement draft secret")
        window.comment.setText("Newer edit")
    elif change == "selection":
        window.table.clearSelection()
        window.table.selectRow(0)
        window.secret.setText("selection draft secret")
    else:
        window.table.clearSelection()
    before = (window.name.text(), window.secret.text(), window.comment.text(),
              window.editing_name, window.selected_name(), window.enter.isChecked())
    release.set()
    editor.settle()
    assert before == (window.name.text(), window.secret.text(), window.comment.text(),
                      window.editing_name, window.selected_name(), window.enter.isChecked())
    assert editor.vault.get("saved-entry")["comment"] == "Saved update"
    if change == "new":
        window.new_button.click()
        editor.settle()
        assert editor.vault.get("new-entry")["secret"] == "new draft secret"


@pytest.mark.parametrize("secret", ["", "replacement secret"])
def test_new_duplicate_name_does_not_overwrite(editor, secret):
    window = editor.window
    original = editor.vault.get("saved-entry")
    window.clear_button.click()
    window.name.setText("saved-entry")
    window.secret.setText(secret)
    window.new_button.click()
    editor.settle()
    assert "already exists" in window.note.text()
    assert editor.vault.get("saved-entry") == original
    assert window.editing_name is None
    assert window.secret.text() == secret


def test_new_duplicate_created_after_table_loaded(editor):
    window = editor.window
    editor.vault.put("concurrent-entry", "Other client's secret", True, "Other comment")
    original = editor.vault.get("concurrent-entry")
    window.clear_button.click()
    window.name.setText("concurrent-entry")
    window.secret.setText("Must not overwrite")
    window.new_button.click()
    editor.settle()
    assert "already exists" in window.note.text()
    assert editor.vault.get("concurrent-entry") == original
    assert window.secret.text() == "Must not overwrite"


@pytest.mark.parametrize("fail", [False, True])
def test_delete_resets_editor_only_on_success(editor, monkeypatch, fail):
    window = editor.window
    window.table.selectRow(0)
    if fail:
        def failed_delete(name):
            raise VaultError("Simulated delete failure")
        monkeypatch.setattr(editor.vault, "delete", failed_delete)
    window.delete_button.click()
    editor.settle()
    if fail:
        assert window.editing_name == "saved-entry"
        assert window.name.text() == "saved-entry"
        assert window.selected_name() == "saved-entry"
        assert "Simulated delete failure" in window.note.text()
    else:
        assert window.editing_name is None
        assert window.name.text() == window.secret.text() == window.comment.text() == ""
        assert window.selected_name() is None
        assert not window.delete_button.isEnabled()
        window.name.setText("new-after-delete")
        window.secret.setText("New password after delete")
        window.new_button.click()
        editor.settle()
        assert window.selected_name() == "new-after-delete"
        assert editor.vault.get("new-after-delete")["secret"] == "New password after delete"


def test_create_only_guard_preserves_regular_put(editor):
    agent, vault = editor.agent, editor.vault
    original = vault.get("saved-entry")
    for extra in ({"create_only": True}, {"create_only": "false"},
                  {"create_only": True, "original_name": "saved-entry"}):
        with pytest.raises(VaultError):
            agent.dispatch({"command": "put", "name": "saved-entry", "secret": "Replacement", **extra})
        assert vault.get("saved-entry") == original
    agent.dispatch({"command": "put", "name": "saved-entry", "secret": "Explicit CLI replacement"})
    assert vault.get("saved-entry")["secret"] == "Explicit CLI replacement"


def test_tabs_wrap_and_keep_selected_page(editor):
    window = editor.window
    window.resize(360, 700)
    editor.wait(lambda: window.tabs.columns == 3)
    tabs = window.tabs
    assert len(tabs.buttons) == 6
    positions = [tabs.grid.getItemPosition(tabs.grid.indexOf(button))[:2] for button in tabs.buttons]
    assert positions == [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2)]
    tabs.buttons[3].click()
    editor.settle()
    assert tabs.currentIndex() == 3
    window.resize(900, 700)
    editor.wait(lambda: tabs.columns == 6)
    assert tabs.currentIndex() == 3 and tabs.buttons[3].isChecked()
    window.resize(360, 700)
    editor.wait(lambda: tabs.columns == 3)
    assert tabs.currentIndex() == 3
    for button in tabs.buttons:
        assert button.isVisible()
        assert tabs.navigation.rect().contains(button.geometry())


def test_keyboard_button_disables_session_and_can_enable_again(editor):
    class Keyboard:
        ready = True
        closes = 0
        def pump(self):
            pass
        def close(self):
            self.closes += 1
            self.ready = False
        def prepare(self):
            self.ready = True
    keyboard = editor.agent.keyboard = Keyboard()
    window = editor.window
    window.refresh()
    editor.settle()
    assert window.prepare_button.text() == "Disable keyboard"
    window.prepare_button.click()
    editor.settle()
    assert keyboard.closes == 1 and not keyboard.ready
    assert window.prepare_button.text() == "Enable keyboard"
    assert not editor.vault.status()["locked"]
    window.prepare_button.click()
    editor.settle()
    assert keyboard.ready
    assert window.prepare_button.text() == "Disable keyboard"


def test_change_master_dialog_confirms_clears_and_locks(editor):
    window = editor.window
    checked = []
    def fill_dialog():
        dialog = window.master_dialog
        fields = {field.accessibleName(): field for field in dialog.findChildren(gui.QLineEdit)}
        fields["Current password"].setText("temporary regression test master")
        fields["New password"].setText("replacement regression test master")
        fields["Confirm new password"].setText("mismatch")
        buttons = dialog.findChild(gui.QDialogButtonBox)
        buttons.button(gui.QDialogButtonBox.StandardButton.Save).click()
        checked.append(dialog.isVisible() and "change-master" not in editor.calls)
        fields["Confirm new password"].setText("replacement regression test master")
        buttons.button(gui.QDialogButtonBox.StandardButton.Save).click()
    QTimer.singleShot(0, fill_dialog)
    window.change_master_password()
    assert checked == [True]
    assert window.master_dialog is None
    editor.settle()
    assert editor.vault.status()["locked"] and window.state["locked"]
    editor.vault.unlock("replacement regression test master")
    assert editor.vault.get("saved-entry")["secret"] == "temporary test secret"


def test_screen_lock_closes_master_change_dialog_without_submitting(editor):
    window = editor.window
    def lock():
        editor.vault.lock()
        window.render(editor.agent.dispatch({"command": "status"}))
    QTimer.singleShot(0, lock)
    window.change_master_password()
    assert window.master_dialog is None
    assert "change-master" not in editor.calls
    assert editor.vault.status()["locked"]


@pytest.mark.parametrize("poll", [False, True])
def test_new_from_selected_entry_creates_without_updating_original(editor, monkeypatch, poll):
    window = editor.window
    window.table.selectRow(0)
    original = editor.vault.get("saved-entry")
    window.name.setText("Separate entry")
    window.secret.setText("Separate secret")
    window.comment.setText("Separate comment")
    window.typing_backend.setCurrentIndex(window.typing_backend.findData("serial"))
    window.serial_layout.setCurrentIndex(window.serial_layout.findData("us"))
    monkeypatch.setattr(window, "confirm_action", lambda *args: pytest.fail("New must not prompt to replace the selected entry"))
    if poll:
        started, release = editor.hold("status")
        window.refresh()
        editor.wait(started.is_set)
    window.new_button.click()
    if poll:
        release.set()
    editor.settle()
    assert editor.vault.get("saved-entry") == original
    created = editor.vault.get("Separate entry")
    assert created["secret"] == "Separate secret"
    assert created["comment"] == "Separate comment"
    assert created["typing_backend"] == "serial" and created["serial_layout"] == "us"
    assert window.selected_name() == "Separate entry"
    window.comment.setText("Updated comment")
    window.save_button.click()
    editor.settle()
    assert len(editor.vault.entries()) == 2
    assert editor.vault.get("Separate entry")["comment"] == "Updated comment"
    assert editor.vault.get("Separate entry")["secret"] == "Separate secret"


def test_new_requires_password_and_clear_is_separate(editor):
    window = editor.window
    window.table.selectRow(0)
    original = editor.vault.get("saved-entry")
    window.name.setText("New name")
    window.new_button.click()
    assert "Enter a password" in window.note.text()
    assert window.name.text() == "New name"
    assert editor.vault.get("saved-entry") == original
    window.secret.setText("Unsaved draft")
    window.clear_button.click()
    assert window.selected_name() is None and window.editing_name is None
    assert window.name.text() == window.secret.text() == ""
    assert not window.save_button.isEnabled()
    assert len(editor.vault.entries()) == 1


def test_create_more_than_three_and_assign_buttons(editor):
    window = editor.window
    for i in range(1, 7):
        window.name.setText(f"Account {i}")
        window.secret.setText(f"Temporary password {i}")
        window.new_button.click()
        editor.settle()
        assert window.selected_name() == f"Account {i}"
    assert window.table.rowCount() == 7
    window.tabs.setCurrentIndex(4)
    editor.settle()
    assert window.buttons_loaded
    window.button_choices[0].setCurrentIndex(window.button_choices[0].findData("Account 5"))
    window.button_choices[1].setCurrentIndex(window.button_choices[1].findData("Account 4"))
    assert len(window.button_choices) == 5
    window.button_choices[3].setCurrentIndex(window.button_choices[3].findData("Account 2"))
    window.button_choices[4].setCurrentIndex(window.button_choices[4].findData("Account 3"))
    window.save_buttons_button.click()
    editor.settle()
    assert editor.vault.buttons() == {"1": "Account 5", "2": "Account 4", "3": None, "4": "Account 2", "5": "Account 3"}
    window.refresh()
    editor.settle()
    assert window.button_choices[0].currentData() == "Account 5"
    window.tabs.setCurrentIndex(0)
    window.reload_entries(select_name="Account 5")
    editor.settle()
    window.name.setText("Work")
    window.save_button.click()
    editor.settle()
    window.tabs.setCurrentIndex(4)
    editor.settle()
    assert window.button_choices[0].currentData() == "Work"
    window.lock_button.click()
    editor.settle()
    assert all(choice.count() == 0 for choice in window.button_choices)


@pytest.mark.parametrize("action", ["save", "new", "edit", "keyboard", "lock"])
def test_save_during_poll_is_queued_but_newer_actions_cancel_it(editor, action):
    window = editor.window
    window.clear_button.click()
    window.name.setText("New during poll")
    window.secret.setText("Temporary password")
    started, release = editor.hold("status")
    window.refresh()
    editor.wait(started.is_set)
    window.new_button.click()
    assert window.pending_save_revision is not None
    if action == "new":
        window.clear_button.click()
    elif action == "edit":
        window.name.setText("Changed draft")
    elif action == "keyboard":
        window.typing_backend.setCurrentIndex(1)
    elif action == "lock":
        window.lock_button.click()
    release.set()
    editor.settle()
    if action == "save":
        assert editor.vault.get("New during poll")["secret"] == "Temporary password"
        assert window.selected_name() == "New during poll"
    elif action == "lock":
        assert editor.vault.status()["locked"]
        assert "put" not in editor.calls
    else:
        assert [entry["name"] for entry in editor.vault.entries()] == ["saved-entry"]
        assert "put" not in editor.calls


def test_per_password_keyboard_selection(editor):
    window = editor.window
    window.table.selectRow(0)
    assert window.typing_backend.currentData() == "desktop"
    window.typing_backend.setCurrentIndex(window.typing_backend.findData("serial"))
    assert not window.serial_controls.isHidden()
    window.serial_layout.setCurrentIndex(window.serial_layout.findData("us"))
    window.save_button.click()
    editor.settle()
    assert editor.vault.get("saved-entry")["typing_backend"] == "serial"
    assert window.typing_backend.currentData() == "serial"
    assert window.serial_layout.currentData() == "us"
    assert editor.vault.get("saved-entry")["serial_layout"] == "us"
    assert "USB serial" in window.table.item(0, 0).toolTip()
    window.clear_button.click()
    assert window.typing_backend.currentData() == "desktop"
    assert window.serial_controls.isHidden()
    assert window.serial_layout.currentData() == "se"
    window.name.setText("Desktop entry")
    window.secret.setText("Temporary desktop password")
    window.new_button.click()
    editor.settle()
    window.reload_entries(select_name="saved-entry")
    editor.settle()
    assert window.typing_backend.currentData() == "serial"
    window.table.item(window.table.currentRow(), 2).setText("Inline comment")
    editor.settle()
    assert editor.vault.get("saved-entry")["typing_backend"] == "serial"
    window.name.setText("Renamed serial entry")
    window.save_button.click()
    editor.settle()
    assert window.typing_backend.currentData() == "serial"
    assert editor.vault.get("Renamed serial entry")["typing_backend"] == "serial"
    assert editor.vault.get("Renamed serial entry")["serial_layout"] == "us"
    window.typing_backend.setCurrentIndex(0)
    window.save_button.click()
    editor.settle()
    assert editor.vault.get("Renamed serial entry").get("typing_backend", "desktop") == "desktop"


def test_usb_port_selection_refresh_save_and_status(editor, monkeypatch):
    from deck_vault import serial_keyboard
    window = editor.window
    monkeypatch.setattr(serial_keyboard, "serial_ports", lambda: [
        {"port": "/dev/serial/by-id/test-adapter", "candidate": True}])
    window.serial_refresh_button.click()
    editor.settle()
    assert window.serial_port.findText("/dev/serial/by-id/test-adapter") >= 0
    window.serial_port.setCurrentText("/dev/serial/by-id/test-adapter")
    window.serial_port_save_button.click()
    editor.settle()
    assert editor.vault.status()["serial_port"] == "/dev/serial/by-id/test-adapter"
    window.serial_port.setCurrentText("/dev/ttyUSB9")
    window.refresh()
    editor.settle()
    assert window.serial_port.currentText() == "/dev/ttyUSB9"  # Polling preserves draft.
    window.serial_refresh_button.click()
    editor.settle()
    assert window.serial_port.currentText() == "/dev/ttyUSB9"
    window.serial_port.setCurrentText("auto")
    window.serial_port_save_button.click()
    editor.settle()
    assert editor.vault.status()["serial_port"] == "auto"


def test_confirmation_pauses_status_polling(editor, monkeypatch):
    window = editor.window
    seen = []
    def answer(dialog):
        seen.append(window.poll_timer.isActive())
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "exec", answer)
    window.poll_timer.start()
    # A poll during the dialog would mark the window busy and drop the confirmed command.
    assert gui.App.confirm_action(window, "Title", "Text")
    assert seen == [False] and window.poll_timer.isActive()
    window.poll_timer.stop()
    assert gui.App.confirm_action(window, "Title", "Text")
    assert seen == [False, False] and not window.poll_timer.isActive()


def test_dead_agent_is_reported_once_and_never_blocks_closing(editor, monkeypatch):
    window = editor.window
    def gone(command, **fields):
        raise VaultError("Deck Vault is not running. Open the app first.")
    monkeypatch.setattr(gui, "rpc", gone)
    window.refresh()
    editor.settle()
    assert window.alert_box is None and "not running" in window.note.text()  # Only a client: no verdict.
    window.host = SimpleNamespace(thread=SimpleNamespace(is_alive=lambda: False))
    for _ in range(2):
        window.refresh()
        editor.settle()
        assert "stopped working" in window.note.text()
    box = window.alert_box
    assert box.isVisible() and "Close Deck Vault and open it again" in box.text()
    box.accept()
    window.refresh()
    editor.settle()
    assert window.alert_box is None  # Reported once.
    assert not window.closed
    window.close()
    editor.wait(lambda: window.closed)
    assert not window.isVisible()
