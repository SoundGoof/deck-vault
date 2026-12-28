"""Qt Widgets front end. The vault agent runs on a thread of this process."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import os
import resource
import shlex
import sys
import uuid

from PySide6.QtCore import QEvent, QMimeData, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QClipboard, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton,
    QPlainTextEdit, QProgressBar, QSizePolicy, QSpinBox, QDoubleSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from .service import HostedAgent, rpc
from .paths import launcher_path, version
from .storage import PASSWORD_SLOTS, SERIAL_LAYOUTS, VaultError


HARDWARE_COMMANDS = frozenset({"yubikey-enroll", "yubikey-unlock", "change-master", "change-master-begin", "change-master-next"})
BACKGROUND_COMMANDS = frozenset({"status", "list", "history", "hotp-list"})
# Failures of these must not hide in the status line at the bottom of the window.
ALERT_COMMANDS = HARDWARE_COMMANDS | {"yubikey-remove"}
CLIPBOARD_MARKER = "application/x-deck-vault-copy"


def label(text="", parent=None):
    widget = QLabel(text, parent)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


def password_field():
    field = QLineEdit()
    field.setEchoMode(QLineEdit.EchoMode.Password)
    field.setMaxLength(4096)
    return field


def form_layout(parent=None):
    form = QFormLayout(parent)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    return form


class ResponsiveTabs(QWidget):
    """Keep every page selector visible: one wide row or two narrow rows."""
    currentChanged = Signal(int)

    def __init__(self):
        super().__init__()
        self.buttons = []
        self.columns = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.navigation = QWidget()
        self.navigation.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.grid = QGridLayout(self.navigation)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(4)
        self.group = QButtonGroup(self)
        self.group.idClicked.connect(self.setCurrentIndex)
        self.stack = QStackedWidget()
        self.stack.currentChanged.connect(self.selected)
        layout.addWidget(self.navigation)
        layout.addWidget(self.stack, 1)

    def addTab(self, page, title):
        index = len(self.buttons)
        button = QPushButton(title)
        button.setCheckable(True)
        button.setAccessibleName(title + " tab")
        self.buttons.append(button)
        self.group.addButton(button, index)
        self.stack.addWidget(page)
        button.setChecked(index == self.currentIndex())
        self.reflow()
        return index

    def currentIndex(self):
        return self.stack.currentIndex()

    def setCurrentIndex(self, index):
        if 0 <= index < len(self.buttons):
            self.stack.setCurrentIndex(index)

    def selected(self, index):
        if 0 <= index < len(self.buttons):
            self.buttons[index].setChecked(True)
        self.currentChanged.emit(index)

    def reflow(self):
        if not self.buttons:
            return
        count = len(self.buttons)
        wide = max(button.sizeHint().width() for button in self.buttons) * count + self.grid.spacing() * (count - 1)
        columns = count if self.width() >= wide else (count + 1) // 2
        if columns == self.columns and self.grid.count() == count:
            return
        for column in range(max(self.columns, columns)):
            self.grid.setColumnStretch(column, 0)
        while self.grid.count():
            self.grid.takeAt(0)
        for index, button in enumerate(self.buttons):
            self.grid.addWidget(button, index // columns, index % columns)
        for column in range(columns):
            self.grid.setColumnStretch(column, 1)
        self.columns = columns

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()


class PasswordTable(QTableWidget):
    def __init__(self):
        super().__init__(0, 5)
        self.setHorizontalHeaderLabels(["Password name", "↵", "Comment", "⌨", "⧉"])
        self.horizontalHeaderItem(1).setToolTip("Press Enter after typing this password")
        self.horizontalHeaderItem(3).setToolTip("Keyboard type: PC = desktop, USB = CH9329 serial keyboard. Change Type using in the editor and save.")
        self.horizontalHeaderItem(4).setToolTip("Copy this saved password to the clipboard")
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setMinimumSectionSize(32)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.moveSection(1, 4)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(0, 140)
        self.setColumnWidth(1, 32)
        self.setColumnWidth(2, 100)
        self.setColumnWidth(3, 36)
        self.setColumnWidth(4, 32)
        self.deselected_on_press = False

    def mousePressEvent(self, event):
        self.deselected_on_press = False
        index = self.indexAt(event.position().toPoint())
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() == Qt.KeyboardModifier.NoModifier
                and self.state() != QAbstractItemView.State.EditingState
                and self.selectionModel().hasSelection()
                and (not index.isValid() or (index.column() == 0 and self.selectionModel().isRowSelected(index.row())))):
            self.clearSelection()
            self.setCurrentItem(None)
            self.deselected_on_press = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self.deselected_on_press and event.button() == Qt.MouseButton.LeftButton:
            self.deselected_on_press = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.state() != QAbstractItemView.State.EditingState:
            self.clearSelection()
            self.setCurrentItem(None)
            event.accept()
            return
        super().keyPressEvent(event)


class App(QWidget):
    def __init__(self):
        super().__init__()
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.busy = False
        self.closed = False
        self.close_requested = False
        self.state = None
        self.future = None
        self.hotp_export_dialog = None
        self.master_dialog = None
        self.revealed_saved = False
        self.reveal_timer = QTimer(self)
        self.reveal_timer.setSingleShot(True)
        self.reveal_timer.setInterval(10000)
        self.reveal_timer.timeout.connect(self.hide_password)
        self.pending_secret_action = None
        self.clipboard_token = None
        self.clipboard_timer = QTimer(self)
        self.clipboard_timer.setSingleShot(True)
        self.clipboard_timer.setInterval(30000)
        self.clipboard_timer.timeout.connect(self.clear_copied_password)
        self.hotp_snapshot = None
        self.history_snapshot = None
        self.pending_timeout = None
        self.pending_repeat_block = None
        self.pending_table_edits = {}
        self.table_edit_inflight = False
        self.editing_name = None
        self.editor_revision = 0
        self.pending_lock = None
        self.buttons_loaded = False
        self.pending_save_revision = None
        self.setWindowTitle("Deck Vault")
        self.setWindowIcon(QIcon.fromTheme("dialog-password"))
        self.resize(420, 650)
        self.setMinimumSize(360, 480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 16, 12, 16)
        layout.setSpacing(16)
        header = QHBoxLayout()
        title = label("Deck Vault")
        font = title.font()
        font.setPointSize(25)
        font.setBold(True)
        title.setFont(font)
        header.addWidget(title)
        header.addStretch()
        self.badge = label("Connecting…")
        header.addWidget(self.badge)
        layout.addLayout(header)
        layout.addWidget(label("Your passwords. One button away."))
        self.pages = QStackedWidget()
        self.pages.setEnabled(False)
        layout.addWidget(self.pages, 1)
        self.build_locked_view()
        self.build_unlocked_view()
        self.note = label()
        self.note.setMinimumHeight(45)
        self.note.setAccessibleName("Vault status")
        layout.addWidget(self.note)
        self.cancel_button = QPushButton("Cancel YubiKey operation")
        self.cancel_button.clicked.connect(self.cancel_yubikey)
        self.cancel_button.hide()
        layout.addWidget(self.cancel_button)
        self.host = None  # The in-process agent, set by run(); None in tests.
        self.agent_failure_shown = False
        self.touch_dialog = None
        self.touch_status = None
        self.alert_box = None
        self.cancel_requested = False

        self.completion_timer = QTimer(self)
        self.completion_timer.setInterval(40)
        self.completion_timer.timeout.connect(self.complete)
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(2000)
        self.poll_timer.timeout.connect(self.refresh)
        self.poll_timer.start()
        self.refresh()

    def build_locked_view(self):
        self.locked_page = QWidget()
        layout = QVBoxLayout(self.locked_page)
        layout.setContentsMargins(0, 12, 0, 0)
        self.auth_title = label("Create your vault")
        font = self.auth_title.font()
        font.setPointSize(15)
        font.setBold(True)
        self.auth_title.setFont(font)
        layout.addWidget(self.auth_title)
        form = form_layout()
        form.setVerticalSpacing(12)
        self.master = password_field()
        self.master.setAccessibleName("Master password")
        self.master.setPlaceholderText("At least 12 characters for a new vault")
        form.addRow("Master password", self.master)
        self.confirm = password_field()
        self.confirm.setAccessibleName("Confirm master password")
        self.confirm_label = label("Confirm password")
        form.addRow(self.confirm_label, self.confirm)
        layout.addLayout(form)
        self.auth_button = QPushButton("Create vault")
        self.auth_button.clicked.connect(self.unlock)
        layout.addWidget(self.auth_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.unlock_key = QComboBox()
        self.unlock_key.setAccessibleName("YubiKey to unlock with")
        layout.addWidget(self.unlock_key)
        self.unlock_pin = password_field()
        self.unlock_pin.setPlaceholderText("YubiKey PIN")
        self.unlock_pin.setAccessibleName("YubiKey unlock PIN")
        layout.addWidget(self.unlock_pin)
        self.yubikey_unlock_button = QPushButton("Unlock with YubiKey — touch only")
        self.yubikey_unlock_button.clicked.connect(self.unlock_yubikey)
        self.unlock_pin.returnPressed.connect(self.unlock_yubikey)
        layout.addWidget(self.yubikey_unlock_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.unlock_key.currentIndexChanged.connect(self.update_unlock_key)
        self.master.returnPressed.connect(self.unlock)
        self.confirm.returnPressed.connect(self.unlock)
        layout.addWidget(label("Saved passwords are encrypted on disk.\nYour master password cannot be recovered."))
        layout.addStretch()
        self.pages.addWidget(self.locked_page)

    def build_unlocked_view(self):
        self.unlocked_page = QWidget()
        layout = QVBoxLayout(self.unlocked_page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        toolbar = QHBoxLayout()
        self.keyboard_label = label()
        layout.addWidget(self.keyboard_label)
        self.prepare_button = QPushButton("Enable keyboard")
        self.prepare_button.clicked.connect(self.prepare)
        toolbar.addWidget(self.prepare_button)
        self.lock_button = QPushButton("Lock vault")
        self.lock_button.clicked.connect(lambda: self.work("lock", lambda _: self.refresh()))
        toolbar.addWidget(self.lock_button)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        self.tabs = ResponsiveTabs()
        layout.addWidget(self.tabs, 1)
        passwords = QWidget()
        self.tabs.addTab(passwords, "Passwords")
        layout = QVBoxLayout(passwords)
        layout.setContentsMargins(0, 12, 0, 0)

        self.table = PasswordTable()
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self.select)
        self.table.itemChanged.connect(self.edit_table_entry)
        self.table.setToolTip("Click the selected name again, click empty space, or press Escape to deselect.\n"
                             "Drag column borders to resize. Double-click a comment to edit and save it.")
        self.table.setAccessibleName("Saved passwords")
        layout.addWidget(self.table, 1)

        editor = QGroupBox("Add or edit a password")
        form = form_layout(editor)
        self.name = QLineEdit()
        self.name.setMaxLength(100)
        self.name.setPlaceholderText("Any unique name, e.g. Email or Work")
        name_controls = QHBoxLayout()
        name_controls.addWidget(self.name, 1)
        self.clear_button = QPushButton("Clear")
        self.clear_button.setToolTip("Clear the form and selection. Unsaved edits are discarded.")
        self.clear_button.clicked.connect(self.clear_form)
        name_controls.addWidget(self.clear_button)
        form.addRow("Name", name_controls)
        self.secret = password_field()
        self.secret.setPlaceholderText("Enter a password to save")
        secret_controls = QHBoxLayout()
        secret_controls.addWidget(self.secret, 1)
        self.show_secret_button = QToolButton()
        self.show_secret_button.setText("Show")
        self.show_secret_button.setAccessibleName("Show password")
        self.show_secret_button.setToolTip("Show the entered password, or the selected saved password if the field is empty")
        self.show_secret_button.clicked.connect(self.toggle_password_visibility)
        secret_controls.addWidget(self.show_secret_button)
        self.copy_secret_button = QToolButton()
        self.copy_secret_button.setText("Copy")
        self.copy_secret_button.setAccessibleName("Copy password")
        self.copy_secret_button.setToolTip("Copy the entered password, or the selected saved password if the field is empty")
        self.copy_secret_button.clicked.connect(lambda: self.access_password("copy"))
        secret_controls.addWidget(self.copy_secret_button)
        form.addRow("Password", secret_controls)
        self.comment = QLineEdit()
        self.comment.setMaxLength(4096)
        self.comment.setPlaceholderText("Optional comment")
        form.addRow("Comment", self.comment)
        self.typing_backend = QComboBox()
        self.typing_backend.addItem("Desktop keyboard", "desktop")
        self.typing_backend.addItem("USB serial keyboard", "serial")
        self.typing_backend.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.typing_backend.setMinimumContentsLength(10)
        self.typing_backend.setAccessibleName("Type password using")
        self.typing_backend.setToolTip("Saved per password. USB uses the connected CH9329 adapter; it never falls back to desktop typing.")
        form.addRow("Type using", self.typing_backend)
        self.serial_controls = QWidget()
        serial_row = QHBoxLayout(self.serial_controls)
        serial_row.setContentsMargins(0, 0, 0, 0)
        self.serial_layout = QComboBox()
        for code, name in SERIAL_LAYOUTS.items():
            self.serial_layout.addItem(name, code)
        self.serial_layout.setAccessibleName("Receiving USB keyboard layout")
        self.serial_layout.setToolTip("Must match the keyboard layout on the receiving computer. Saved per password. Release held modifiers and turn Caps Lock off before typing.")
        serial_row.addWidget(self.serial_layout, 1)
        self.serial_check_button = QPushButton("Check USB")
        self.serial_check_button.setToolTip("Read device status without typing any characters")
        self.serial_check_button.clicked.connect(self.check_serial)
        serial_row.addWidget(self.serial_check_button)
        self.serial_layout_label = label("USB layout")
        form.addRow(self.serial_layout_label, self.serial_controls)
        self.typing_backend.currentIndexChanged.connect(self.update_serial_controls)
        self.update_serial_controls()
        self.enter = QCheckBox("Press Enter after typing")
        form.addRow("", self.enter)
        buttons = QHBoxLayout()
        self.new_button = QPushButton("New")
        self.new_button.setAccessibleName("New password")
        self.new_button.setToolTip("Create a new entry from this form. Requires an unused name and a password.")
        self.new_button.clicked.connect(self.new_password)
        buttons.addWidget(self.new_button)
        self.save_button = QPushButton("Save")
        self.save_button.setToolTip("Update the selected entry. Leave Password blank to keep its saved password.")
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self.save)
        buttons.addWidget(self.save_button)
        self.delete_button = QPushButton("Delete selected")
        self.delete_button.clicked.connect(self.delete)
        self.delete_button.setEnabled(False)
        buttons.addWidget(self.delete_button)
        buttons.addStretch()
        form.addRow(buttons)
        layout.addWidget(editor)
        self.name.textChanged.connect(self.update_password_hint)
        for field in (self.name, self.secret, self.comment):
            field.textChanged.connect(self.editor_changed)
        self.enter.toggled.connect(self.editor_changed)
        self.typing_backend.currentIndexChanged.connect(self.editor_changed)
        self.serial_layout.currentIndexChanged.connect(self.editor_changed)

        idle = form_layout()
        timeout_controls = QHBoxLayout()
        self.timeout = QSpinBox()
        self.timeout.setRange(30, 86400)
        self.timeout.setSuffix(" seconds")
        self.timeout.setValue(300)
        self.timeout.setAccessibleName("Auto-lock timeout")
        self.disable_idle_lock = QCheckBox("Disable idle auto-lock")
        self.disable_idle_lock.setToolTip("Saved immediately. Screen locking still locks the vault.")
        self.disable_idle_lock.toggled.connect(lambda disabled: self.timeout.setEnabled(not disabled))
        self.disable_idle_lock.clicked.connect(self.set_timeout)
        timeout_controls.addWidget(self.timeout)
        self.timeout_button = QPushButton("Set")
        self.timeout_button.clicked.connect(self.set_timeout)
        self.disable_idle_lock.toggled.connect(lambda disabled: self.timeout_button.setEnabled(not disabled))
        timeout_controls.addWidget(self.timeout_button)
        idle.addRow(self.disable_idle_lock, timeout_controls)
        repeat_controls = QHBoxLayout()
        self.repeat_block = QDoubleSpinBox()
        self.repeat_block.setRange(0, 60)
        self.repeat_block.setDecimals(1)
        self.repeat_block.setSingleStep(0.5)
        self.repeat_block.setSuffix(" seconds")
        self.repeat_block.setSpecialValueText("Off")
        self.repeat_block.setValue(2)
        self.repeat_block.setAccessibleName("Repeat block")
        self.repeat_block.setToolTip("After a password or token is typed, typing the same one again is refused "
                                     "for this long. Stops a bouncing or double-pressed button.")
        repeat_controls.addWidget(self.repeat_block)
        self.repeat_block_button = QPushButton("Set")
        self.repeat_block_button.clicked.connect(self.set_repeat_block)
        repeat_controls.addWidget(self.repeat_block_button)
        idle.addRow("Block repeated typing for", repeat_controls)
        layout.addLayout(idle)
        history_page = QWidget()
        history_layout = QVBoxLayout(history_page)
        history_layout.setContentsMargins(0, 12, 0, 0)
        history_layout.addWidget(label("Password and HOTP use, newest first. Secrets and codes are never logged."))
        self.history_table = QTableWidget(0, 3)
        self.history_table.setHorizontalHeaderLabels(["Time (local)", "Password name", "Result"])
        self.history_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.history_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.history_table.verticalHeader().hide()
        self.history_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.history_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.history_table.setAlternatingRowColors(True)
        history_layout.addWidget(self.history_table, 1)
        history_layout.addWidget(label("Shows the latest 200 events. The full history is encrypted inside the vault.\n‘Completion unknown’ means the app was interrupted or locked before it could save the result."))
        refresh_history = QPushButton("Refresh history")
        refresh_history.clicked.connect(self.reload_history)
        history_layout.addWidget(refresh_history, alignment=Qt.AlignmentFlag.AlignLeft)
        self.tabs.addTab(history_page, "Usage log")
        key_page = QWidget()
        key_layout = QVBoxLayout(key_page)
        self.yubikey_status = label()
        key_layout.addWidget(self.yubikey_status)
        key_layout.addWidget(label("Keep your master password as a recovery option. Touch-only unlocking lets anyone holding your key unlock this vault."))
        # Adding and removing are separate tasks: two titled sections with space between.
        add_section = QGroupBox("Add a YubiKey")
        add_layout = QVBoxLayout(add_section)
        form = form_layout()
        self.yubikey_name = QLineEdit()
        self.yubikey_name.setMaxLength(80)
        self.yubikey_name.setPlaceholderText("For example: Backup key")
        form.addRow("Key name", self.yubikey_name)
        self.yubikey_mode = QComboBox()
        self.yubikey_mode.addItem("Touch only", "touch")
        self.yubikey_mode.addItem("PIN + touch", "pin")
        form.addRow("Unlock mode", self.yubikey_mode)
        self.enroll_master = password_field()
        form.addRow("Master password", self.enroll_master)
        add_layout.addLayout(form)
        add_layout.addWidget(label("Click Add YubiKey to enter your existing YubiKey FIDO2 PIN, then touch the key twice. This does not set a new PIN. Touch-only mode does not ask for a PIN when unlocking."))
        self.enroll_button = QPushButton("Add YubiKey")
        self.enroll_button.clicked.connect(self.enroll_yubikey)
        add_layout.addWidget(self.enroll_button)
        key_layout.addWidget(add_section)
        key_layout.addSpacing(24)
        registered_section = QGroupBox("Registered keys")
        registered_layout = QVBoxLayout(registered_section)
        registered = form_layout()
        self.registered_key = QComboBox()
        self.registered_key.setAccessibleName("Registered YubiKey")
        registered.addRow("Registered key", self.registered_key)
        registered_layout.addLayout(registered)
        self.remove_key_button = QPushButton("Remove selected YubiKey")
        self.remove_key_button.clicked.connect(self.remove_yubikey)
        registered_layout.addWidget(self.remove_key_button)
        registered_layout.addWidget(label("To change a key's unlock mode, remove it and add it again."))
        key_layout.addWidget(registered_section)
        key_layout.addStretch()
        self.tabs.addTab(key_page, "YubiKey")
        self.build_hotp_view()
        self.build_buttons_view()
        settings_page = QWidget()
        settings_layout = QVBoxLayout(settings_page)
        settings_layout.addWidget(label("USB keyboard port (applies to all USB passwords)"))
        port_row = QHBoxLayout()
        self.serial_port = QComboBox()
        self.serial_port.setEditable(True)
        self.serial_port.addItem("auto")
        self.serial_port.setMinimumContentsLength(12)
        self.serial_port.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.serial_port.setAccessibleName("USB keyboard serial port")
        self.serial_port.setToolTip("Choose auto, select a detected port, or enter a /dev/ path. Prefer /dev/serial/by-id paths.")
        port_row.addWidget(self.serial_port, 1)
        self.serial_refresh_button = QPushButton("Refresh ports")
        self.serial_refresh_button.clicked.connect(self.refresh_serial_ports)
        port_row.addWidget(self.serial_refresh_button)
        self.serial_port_save_button = QPushButton("Save port")
        self.serial_port_save_button.clicked.connect(self.save_serial_port)
        port_row.addWidget(self.serial_port_save_button)
        settings_layout.addLayout(port_row)
        settings_layout.addWidget(label("Auto detects a single WCH/CH9329 adapter candidate. With multiple adapters, select the intended port and save."))
        self.settings_serial_check = QPushButton("Check USB")
        self.settings_serial_check.clicked.connect(self.check_serial)
        settings_layout.addWidget(self.settings_serial_check)
        settings_layout.addWidget(label("Change the master password while keeping your entries, button assignments, and history."))
        self.change_master_button = QPushButton("Change master password…")
        self.change_master_button.clicked.connect(self.change_master_password)
        settings_layout.addWidget(self.change_master_button)
        settings_layout.addWidget(label("Requires your current password. If a YubiKey is enrolled, connect it to preserve its access. The vault locks after the change."))
        settings_layout.addStretch()
        self.version_label = label(f"Deck Vault version {version()}")
        settings_layout.addWidget(self.version_label)
        self.tabs.addTab(settings_page, "Settings")
        self.tabs.currentChanged.connect(self.tab_changed)
        self.pages.addWidget(self.unlocked_page)

    def tab_changed(self, index):
        if index == 1:
            self.reload_history()
        elif index == 3:
            self.reload_hotp()
        elif index == 4:
            self.reload_buttons()

    def build_buttons_view(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(label("Save as many passwords as you need in Passwords. Choose which ones the five bottom-row buttons type here."))
        form = form_layout()
        self.button_choices = []
        for slot in PASSWORD_SLOTS:
            choice = QComboBox()
            choice.setMinimumWidth(0)
            choice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            choice.setMinimumContentsLength(10)
            choice.setAccessibleName(f"Password for Pass {slot}")
            form.addRow(f"Pass {slot}", choice)
            self.button_choices.append(choice)
        layout.addLayout(form)
        self.save_buttons_button = QPushButton("Save button assignments")
        self.save_buttons_button.clicked.connect(self.save_buttons)
        layout.addWidget(self.save_buttons_button)
        layout.addWidget(label("Pass 1–5 run left to right along the bottom row. Open Vault and Lock Vault are on the second row. An unassigned button types nothing. Renaming a password keeps its assignment; deleting it unassigns it."))
        layout.addStretch()
        self.tabs.addTab(page, "Buttons")

    def reload_buttons(self):
        if self.state is None or self.state["locked"] or self.busy:
            return
        def loaded(result):
            for slot, choice in enumerate(self.button_choices, 1):
                choice.clear()
                choice.addItem("Unassigned", None)
                for name in result["names"]:
                    choice.addItem(name, name)
                choice.setCurrentIndex(max(0, choice.findData(result["assignments"][str(slot)])))
            self.buttons_loaded = True
        self.work("buttons", loaded)

    def save_buttons(self):
        if self.busy:
            self.note.setText("An operation is in progress. Try saving the assignments again shortly.")
            return
        if not self.buttons_loaded:
            self.reload_buttons()
            return
        assignments = {str(slot): choice.currentData() for slot, choice in enumerate(self.button_choices, 1)}
        self.work("buttons-set", lambda _: self.note.setText("Stream Deck button assignments saved."),
                  assignments=assignments)

    def build_hotp_view(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(label("Create a token, import its CSV as HOTP 6-digit in Duo, then assign it to your user."))
        form = form_layout()
        self.hotp_name = QLineEdit("duo")
        self.hotp_name.setMaxLength(100)
        new_token = QHBoxLayout()
        new_token.addWidget(self.hotp_name)
        create = QPushButton("Create")
        create.setAccessibleName("Create HOTP token")
        create.clicked.connect(self.create_hotp)
        new_token.addWidget(create)
        form.addRow("New token", new_token)
        layout.addLayout(form)
        self.hotp_choice = QComboBox()
        self.hotp_choice.currentIndexChanged.connect(self.select_hotp)
        layout.addWidget(self.hotp_choice)
        self.hotp_counter = label()
        layout.addWidget(self.hotp_counter)
        enter_row = QHBoxLayout()
        self.hotp_enter = QCheckBox("Press Enter after the code")
        enter_row.addWidget(self.hotp_enter)
        self.hotp_settings = QPushButton("Set")
        self.hotp_settings.setAccessibleName("Save HOTP Enter setting")
        self.hotp_settings.clicked.connect(self.save_hotp_settings)
        enter_row.addWidget(self.hotp_settings)
        layout.addLayout(enter_row)
        export_row = QHBoxLayout()
        self.hotp_export_button = QPushButton("Duo import CSV…")
        self.hotp_export_button.clicked.connect(self.export_hotp)
        export_row.addWidget(self.hotp_export_button)
        self.hotp_resync_button = QPushButton("Resync codes…")
        self.hotp_resync_button.clicked.connect(self.resync_hotp)
        export_row.addWidget(self.hotp_resync_button)
        layout.addLayout(export_row)
        self.hotp_delete_button = QPushButton("Delete token…")
        self.hotp_delete_button.clicked.connect(self.delete_hotp)
        layout.addWidget(self.hotp_delete_button)
        layout.addWidget(label("Stream Deck Run Command"))
        self.hotp_command = QLineEdit()
        self.hotp_command.setReadOnly(True)
        layout.addWidget(self.hotp_command)
        layout.addWidget(label("Focus Duo’s passcode field first.\nEach attempt consumes a code."))
        layout.addStretch()
        self.tabs.addTab(page, "HOTP")

    def reload_hotp(self):
        if self.state is None or self.state["locked"]:
            return
        def loaded(tokens):
            if tokens == self.hotp_snapshot:
                return
            selected = self.hotp_choice.currentText()
            previous = self.hotp_choice.currentData()
            enter_edit = self.hotp_enter.isChecked()
            self.hotp_choice.blockSignals(True)
            self.hotp_choice.clear()
            for token in tokens:
                self.hotp_choice.addItem(token["name"], token)
            index = self.hotp_choice.findText(selected)
            if index >= 0:
                self.hotp_choice.setCurrentIndex(index)
            self.hotp_choice.blockSignals(False)
            self.select_hotp()
            current = self.hotp_choice.currentData()
            if previous and current and previous["name"] == current["name"] and previous["enter"] == current["enter"]:
                self.hotp_enter.setChecked(enter_edit)
            self.hotp_snapshot = tokens
        self.work("hotp-list", loaded)

    def select_hotp(self):
        token = self.hotp_choice.currentData()
        for widget in (self.hotp_enter, self.hotp_settings, self.hotp_export_button, self.hotp_resync_button, self.hotp_delete_button):
            widget.setEnabled(token is not None)
        self.hotp_counter.setText(f"Next counter: {token['counter']}" if token else "No HOTP tokens yet.")
        self.hotp_enter.setChecked(bool(token and token["enter"]))
        executable = str(launcher_path())
        self.hotp_command.setText(shlex.join([executable, "hotp-type", token["name"]]) if token else "")

    def create_hotp(self):
        self.work("hotp-create", lambda _: self.reload_hotp(), name=self.hotp_name.text())

    def save_hotp_settings(self):
        if self.hotp_choice.currentData():
            self.work("hotp-settings", lambda _: self.reload_hotp(), name=self.hotp_choice.currentText(), enter=self.hotp_enter.isChecked())

    def hotp_master_prompt(self):
        self.poll_timer.stop()
        try:
            password, accepted = QInputDialog.getText(self, "Confirm master password", "Vault master password:", QLineEdit.EchoMode.Password)
            return password if accepted and password else None
        finally:
            if not self.closed:
                self.poll_timer.start()

    def export_hotp(self):
        if self.busy or not self.hotp_choice.currentData():
            return
        name = self.hotp_choice.currentText()
        password = self.hotp_master_prompt()
        if password is None:
            return
        self.work("hotp-export", self.show_hotp_csv, name=name, password=password)

    def show_hotp_csv(self, csv):
        self.show_hotp_text("Duo import CSV — contains token secret",
                            "Choose HOTP 6-digit in Duo. Copy this CSV, import it and assign the token to your user. Keep the token secret private.", csv)

    def resync_hotp(self):
        if self.busy or not self.hotp_choice.currentData():
            return
        if not self.confirm_action("Generate resync codes?", "Open Duo → Hardware Tokens → your token → Resync Token first. This will generate and consume three consecutive codes."):
            return
        def generated(codes):
            self.show_hotp_text("Duo HOTP resynchronization", "Enter these codes in order in Duo’s Resync Token screen, then submit there. No request has been sent to Duo.",
                                "\n".join(f"{index}. {code}" for index, code in enumerate(codes, 1)))
            self.reload_hotp()
        self.work("hotp-resync", generated, name=self.hotp_choice.currentText())

    def show_hotp_text(self, title, explanation, value):
        dialog = QDialog(self)
        self.hotp_export_dialog = dialog
        dialog.setWindowTitle(title)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label(explanation))
        text = QPlainTextEdit(value)
        text.setReadOnly(True)
        layout.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        def clear(_):
            text.clear()
            self.hotp_export_dialog = None
            dialog.deleteLater()
        dialog.finished.connect(clear)
        dialog.resize(360, 260)
        dialog.open()

    def delete_hotp(self):
        if self.busy or not self.hotp_choice.currentData():
            return
        name = self.hotp_choice.currentText()
        if not self.confirm_action("Delete HOTP token?", f"Delete {name} from this vault? Remove its registration in Duo separately."):
            return
        password = self.hotp_master_prompt()
        if password is not None:
            self.work("hotp-delete", lambda _: self.reload_hotp(), name=name, password=password)

    def work(self, command, callback=None, touch=None, **fields):
        """Run a request off the GUI thread. touch: what to show while the key waits for a touch."""
        if self.closed:
            return
        if command == "lock":
            self.pending_secret_action = None
            self.hide_password()
            self.clear_copied_password()
            self.pending_save_revision = None
            self.pending_timeout = None
            self.pending_repeat_block = None
            self.pending_table_edits.clear()
            if self.busy:
                self.pending_lock = (callback, fields)
                self.pages.setEnabled(False)
                self.note.setText("Locking vault…")
                self.cancel_yubikey()
                return
        if self.busy:
            return
        self.busy = True
        self.cancel_requested = False
        self.command, self.callback = command, callback
        self.cancel_button.setVisible(command in HARDWARE_COMMANDS)
        if command not in BACKGROUND_COMMANDS:
            self.pages.setEnabled(False)
            self.setCursor(Qt.CursorShape.WaitCursor)
        self.future = self.pool.submit(rpc, command, **fields)
        self.completion_timer.start()
        if touch:
            self.show_touch_prompt(touch, steps=2 if command == "yubikey-enroll" else 1)

    def show_touch_prompt(self, detail, steps=1):
        """A prompt nobody can miss: the key only waits about a minute for a touch.

        With steps=2 (enrollment) it also shows which touch the key is waiting for.
        """
        dialog = self.touch_dialog = QDialog(self)
        dialog.setWindowTitle("Touch your YubiKey")
        dialog.setModal(True)
        dialog.setMinimumWidth(460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 24, 24, 16)
        layout.setSpacing(16)
        heading = self.touch_heading = label("Touch your YubiKey now")
        font = heading.font()
        font.setPointSize(22)
        font.setBold(True)
        heading.setFont(font)
        heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        heading.setAccessibleName("YubiKey touch prompt")
        layout.addWidget(heading)
        self.touch_steps = []
        if steps > 1:
            row = QHBoxLayout()
            row.setSpacing(12)
            for _ in range(steps):
                step = label()
                font = step.font()
                font.setPointSize(13)
                step.setFont(font)
                step.setAlignment(Qt.AlignmentFlag.AlignCenter)
                step.setFrameShape(QFrame.Shape.StyledPanel)
                step.setMargin(8)
                row.addWidget(step, 1)
                self.touch_steps.append(step)
            layout.addLayout(row)
        text = label(detail)
        font = text.font()
        font.setPointSize(13)
        text.setFont(font)
        text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(text)
        waiting = QProgressBar()
        waiting.setRange(0, 0)  # Busy indicator: the app is waiting, not frozen.
        waiting.setTextVisible(False)
        layout.addWidget(waiting)
        layout.addWidget(label("The key flashes while it waits. If it is not touched within about a minute, the operation stops and nothing is changed."))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.rejected.connect(self.cancel_yubikey)
        self.touch_step = None
        self.touch_status = None
        if self.touch_steps:
            self.show_touch_step(1)
            # The window's own status polling is paused while a request is running.
            self.touch_timer = QTimer(dialog)
            self.touch_timer.setInterval(200)
            self.touch_timer.timeout.connect(self.poll_touch_step)
            self.touch_timer.start()
        dialog.open()

    def poll_touch_step(self):
        if self.touch_dialog is None:
            return
        if self.touch_status is None:
            try:
                self.touch_status = self.pool.submit(rpc, "status")
            except RuntimeError:  # The window is closing.
                return
        elif self.touch_status.done():
            future, self.touch_status = self.touch_status, None
            try:
                step = future.result().get("touch_step")
            except Exception:
                return
            if type(step) is int and 1 <= step <= len(self.touch_steps):
                self.show_touch_step(step)

    def show_touch_step(self, current):
        if current == self.touch_step:
            return
        self.touch_step = current
        ordinals = ("First", "Second", "Third")
        for number, step in enumerate(self.touch_steps, 1):
            name = ordinals[number - 1] + " touch"
            font = step.font()
            font.setBold(number == current)
            step.setFont(font)
            step.setEnabled(number <= current)
            if number < current:
                step.setText(f"✓  {name} done")
            elif number == current:
                step.setText(f"{number}  {name}: now")
            else:
                step.setText(f"{number}  {name}")
        self.touch_heading.setText("Touch your YubiKey now" if current == 1 else "Touch it once more")

    def alert(self, text):
        """Show a failure where it cannot be missed, without blocking the window's timers."""
        if self.alert_box is not None:
            self.alert_box.close()
        box = self.alert_box = QMessageBox(QMessageBox.Icon.Warning, "Deck Vault", text,
                                           QMessageBox.StandardButton.Ok, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setModal(True)
        box.finished.connect(lambda _: self.forget_alert(box))
        box.open()

    def forget_alert(self, box):
        if self.alert_box is box:
            self.alert_box = None
        box.deleteLater()

    def agent_gone(self):
        return self.host is not None and not self.host.thread.is_alive()

    def close_touch_prompt(self):
        dialog, self.touch_dialog = self.touch_dialog, None
        self.touch_status = None
        if dialog is not None:
            dialog.blockSignals(True)  # Finishing is not cancelling.
            dialog.hide()
            dialog.deleteLater()

    def complete(self):
        if not self.future or not self.future.done():
            return
        self.completion_timer.stop()
        future, callback, command = self.future, self.callback, self.command
        table_edit, self.table_edit_inflight = self.table_edit_inflight, False
        self.future = self.callback = None
        self.busy = False
        self.cancel_button.hide()
        self.close_touch_prompt()
        if self.pending_lock is not None:
            lock_callback, fields = self.pending_lock
            self.pending_lock = None
            self.work("lock", (lambda _: self.finish_close()) if self.close_requested else lock_callback, **fields)
            return
        if command not in BACKGROUND_COMMANDS:
            self.unsetCursor()
            self.pages.setEnabled(self.state is not None)
        try:
            result = future.result()
        except Exception as error:
            self.pending_save_revision = None
            self.note.setText(str(error))
            if self.agent_gone():
                # Its thread locked the vault on the way out; only a restart helps.
                failure = "Deck Vault stopped working internally and the vault is locked. Close Deck Vault and open it again."
                self.note.setText(failure)
                if not self.agent_failure_shown and not self.close_requested:
                    self.agent_failure_shown = True
                    self.alert(failure)
            # A cancellation the user asked for needs no warning; a timeout does.
            elif command in ALERT_COMMANDS and not self.cancel_requested and not self.close_requested:
                self.alert(str(error))
            if command == "timeout":
                self.pending_timeout = None
                self.sync_timeout_controls(self.state["timeout"])
            if command == "repeat-block":
                self.pending_repeat_block = None
                self.repeat_block.setValue(self.state["repeat_block"])
            if table_edit:
                self.pending_table_edits.clear()
                self.table.blockSignals(True)
                for row in range(self.table.rowCount()):
                    name = self.table.item(row, 0)
                    saved = name.data(Qt.ItemDataRole.UserRole) or ""
                    self.table.item(row, 2).setText(saved)
                    enter_item = self.table.item(row, 1)
                    enter = enter_item.data(Qt.ItemDataRole.UserRole)
                    enter_item.setCheckState(Qt.CheckState.Checked if enter else Qt.CheckState.Unchecked)
                    if self.name.text() == name.text():
                        self.comment.setText(saved)
                        self.enter.setChecked(enter)
                self.table.blockSignals(False)
            # Never close until the agent has acknowledged locking.
            if self.close_requested:
                if self.agent_gone():  # Nothing is left to lock: the key went with the agent.
                    self.finish_close()
                    return
                if command != "lock":
                    self.lock_before_close()
                    return
                self.close_requested = False
            if command != "status":
                self.refresh()
            return
        if callback:
            callback(result)
        if self.pending_secret_action is not None and not self.busy and not self.close_requested:
            revision, purpose, name = self.pending_secret_action
            self.pending_secret_action = None
            if revision == self.editor_revision:
                self.access_password(purpose, name)
        if self.pending_save_revision is not None and not self.busy and not self.close_requested:
            (revision, create), self.pending_save_revision = self.pending_save_revision, None
            if revision == self.editor_revision:
                self.save(create=create)
        self.save_pending_timeout()
        self.save_pending_repeat_block()
        self.save_pending_table_edits()
        if self.close_requested and not self.busy and not self.closed:
            self.lock_before_close()

    def refresh(self):
        self.work("status", self.render)

    def render(self, status):
        old = self.state
        self.state = status
        if not status["locked"] and (old is None or old["locked"]
                or old.get("serial_port") != status.get("serial_port")):
            self.serial_port.setCurrentText(status.get("serial_port") or "auto")
        if not status["locked"] and self.pending_timeout is None and (
                old is None or old["locked"] or old["timeout"] != status["timeout"]):
            self.sync_timeout_controls(status["timeout"])
        if not status["locked"] and self.pending_repeat_block is None and (
                old is None or old["locked"] or old["repeat_block"] != status["repeat_block"]):
            self.repeat_block.setValue(status["repeat_block"])
        if status["locked"] and self.hotp_export_dialog:
            self.hotp_export_dialog.reject()
        self.pages.setEnabled(True)
        self.badge.setText("LOCKED" if status["locked"] else "UNLOCKED")
        self.keyboard_label.setText("Desktop keyboard ready" if status["keyboard_ready"] else "Desktop keyboard access needed")
        self.prepare_button.setText("Disable keyboard" if status["keyboard_ready"] else "Enable keyboard")
        self.prepare_button.setToolTip("Disconnect desktop keyboard access" if status["keyboard_ready"]
                                       else "Request permission to type using the desktop keyboard")
        self.sync_yubikey_controls(status, old)
        changed = old is None or any(old[k] != status[k] for k in ("locked", "initialized"))
        if not changed:
            if not status["locked"] and self.tabs.currentIndex() == 1:
                self.reload_history()
            elif not status["locked"] and self.tabs.currentIndex() == 3:
                self.reload_hotp()
            elif not status["locked"] and self.tabs.currentIndex() == 4 and not self.buttons_loaded:
                self.reload_buttons()
            return
        self.clear_password_fields()
        if status["locked"]:
            self.buttons_loaded = False
            for choice in self.button_choices:
                choice.clear()
            self.pending_timeout = None
            self.pending_repeat_block = None
            self.pending_table_edits.clear()
            self.hotp_snapshot = None
            self.history_snapshot = None
            self.table.setRowCount(0)
            self.history_table.setRowCount(0)
            self.hotp_choice.clear()
            self.hotp_name.setText("duo")
            self.select_hotp()
            self.clear_password_editor()
            self.delete_button.setEnabled(False)
            initialized = status["initialized"]
            self.auth_title.setText("Unlock your vault" if initialized else "Create your vault")
            self.auth_button.setText("Unlock" if initialized else "Create vault")
            self.master.setPlaceholderText("Master password" if initialized else "At least 12 characters")
            self.confirm.setVisible(not initialized)
            self.confirm_label.setVisible(not initialized)
            self.pages.setCurrentWidget(self.locked_page)
            self.master.setFocus()
        else:
            self.pages.setCurrentWidget(self.unlocked_page)
            self.clear_password_editor()
            self.note.setText("Save any number of passwords. Assign Pass 1–5 in Buttons.\nFocus your terminal before pressing a password button.")
            self.reload_entries()

    def clear_password_fields(self):
        self.pending_secret_action = None
        self.hide_password()
        self.clear_copied_password()
        if self.master_dialog:
            self.master_dialog.reject()
        for field in (self.master, self.confirm, self.secret, self.unlock_pin, self.enroll_master):
            field.clear()

    def cancel_yubikey(self):
        if self.busy and self.command in HARDWARE_COMMANDS:
            self.cancel_requested = True
            self.pool.submit(rpc, "yubikey-cancel")
            self.note.setText("Cancelling YubiKey operation…")

    def sync_yubikey_controls(self, status, old):
        keys = status.get("yubikeys", [])
        if old is None or old.get("yubikeys") != keys or hasattr(self, "preferred_key"):
            self.unlock_pin.clear()
            unlock_id = getattr(self, "preferred_key", self.unlock_key.currentData())
            registered_id = getattr(self, "preferred_key", self.registered_key.currentData())
            for choice in (self.unlock_key, self.registered_key):
                choice.blockSignals(True)
                choice.clear()
            for item in keys:
                title = item["name"] + (" — PIN + touch" if item["mode"] == "pin" else " — touch only")
                self.unlock_key.addItem(title, item["id"])
                self.registered_key.addItem(title, item["id"])
            self.unlock_key.setCurrentIndex(max(0, self.unlock_key.findData(unlock_id)))
            self.registered_key.setCurrentIndex(max(0, self.registered_key.findData(registered_id)))
            for choice in (self.unlock_key, self.registered_key):
                choice.blockSignals(False)
            if hasattr(self, "preferred_key"):
                del self.preferred_key
            self.registered_key.setEnabled(bool(keys))
            self.remove_key_button.setEnabled(bool(keys))
        self.unlock_key.setVisible(status["locked"] and len(keys) > 1)
        self.yubikey_unlock_button.setVisible(status["locked"] and bool(keys))
        self.yubikey_status.setText(f"Registered keys: {len(keys)}. Connect only the key you select." if keys else "No YubiKey enrolled.")
        self.update_unlock_key()

    def update_unlock_key(self, index=None):
        if index is not None:
            self.unlock_pin.clear()
        keys = self.state.get("yubikeys", []) if self.state else []
        selected = next((item for item in keys if item["id"] == self.unlock_key.currentData()), None)
        mode = selected["mode"] if selected else None
        self.unlock_pin.setVisible(bool(self.state and self.state["locked"] and mode == "pin"))
        self.yubikey_unlock_button.setText("Unlock with YubiKey — " + ("PIN + touch" if mode == "pin" else "touch only"))

    def unlock_yubikey(self):
        if self.busy:
            return
        pin = self.unlock_pin.text()
        key_id = self.unlock_key.currentData()
        self.clear_password_fields()
        self.note.setText("Touch your YubiKey when it flashes.")
        self.work("yubikey-unlock", lambda _: self.refresh(), touch="Touch it once to unlock the vault.",
                  pin=pin or None, key_id=key_id)

    def enroll_yubikey(self):
        if self.busy:
            return
        if self.state is None or "yubikeys" not in self.state:
            self.note.setText("Restart Deck Vault before adding keys.")
            return
        password = self.enroll_master.text()
        if not password:
            self.note.setText("Enter your vault's master password before enrolling the YubiKey.")
            self.enroll_master.setFocus()
            return
        mode = self.yubikey_mode.currentData()
        name = self.yubikey_name.text().strip() or None
        pin = self.ask_enrollment_pin()
        if pin is None:
            return
        self.clear_password_fields()
        self.note.setText("Touch your YubiKey when it flashes. Enrollment requires two touches.")
        def enrolled(result):
            self.preferred_key = result["id"]
            self.yubikey_name.clear()
            self.note.setText("YubiKey added. Lock the vault to try unlocking with it.")
            self.refresh()
        self.work("yubikey-enroll", enrolled,
                  touch="Adding a key takes two touches.\nAfter the first, the key flashes again: touch it a second time.",
                  password=password, pin=pin, mode=mode, name=name)

    def ask_enrollment_pin(self):
        dialog = QInputDialog(self)
        dialog.setWindowTitle("Enroll YubiKey")
        dialog.setLabelText("Enter your existing YubiKey FIDO2 PIN.\nThis is not your vault master password or a new PIN.\nIt is needed for enrollment even in touch-only mode.")
        dialog.setTextEchoMode(QLineEdit.EchoMode.Password)
        dialog.setOkButtonText("Continue")
        # Avoid a status request racing with submission from this modal dialog.
        self.poll_timer.stop()
        try:
            if dialog.exec() != QInputDialog.DialogCode.Accepted:
                return None
            pin = dialog.textValue()
            if not pin:
                self.note.setText("No PIN entered. Enrollment has not started.")
                return None
            return pin
        finally:
            dialog.setTextValue("")
            dialog.deleteLater()
            if not self.closed:
                self.poll_timer.start()

    def remove_yubikey(self):
        if self.busy:
            return
        key_id = self.registered_key.currentData()
        if key_id is None:
            self.note.setText("No registered YubiKey to remove.")
            return
        title = self.registered_key.currentText()
        if self.registered_key.count() == 1:
            consequence = "It is your only registered YubiKey. Afterwards only your master password unlocks the vault, so make sure you know it."
        else:
            consequence = "Your other registered keys and your master password will still work."
        if not self.confirm_action("Remove YubiKey?", f"Remove “{title}”?\n\n{consequence}"):
            return
        self.clear_password_fields()
        def removed(_):
            self.note.setText(f"Removed “{title}”.")
            self.refresh()
        self.work("yubikey-remove", removed, key_id=key_id)

    def unlock(self):
        if self.busy or self.state is None:
            return
        password = self.master.text()
        initialized = self.state["initialized"]
        if not initialized and self.confirm.text() != password:
            self.note.setText("Master passwords do not match.")
            return
        self.clear_password_fields()
        self.note.clear()
        self.work("unlock" if initialized else "init", lambda _: self.refresh(), password=password)

    def change_master_password(self):
        if self.state is None or self.state["locked"] or self.close_requested:
            return
        if self.busy:
            self.note.setText("An operation is in progress. Try Change master password again shortly.")
            return
        dialog = self.master_dialog = QDialog(self)
        dialog.setWindowTitle("Change master password")
        layout = QVBoxLayout(dialog)
        layout.addWidget(label("Enter your current password and a new one of at least 12 characters. The vault will lock after saving."))
        form = form_layout()
        current, new, confirm, pin = (password_field() for _ in range(4))
        for title, field in (("Current password", current), ("New password", new), ("Confirm new password", confirm)):
            field.setAccessibleName(title)
            form.addRow(title, field)
        multiple_keys = len(self.state.get("yubikeys", [])) > 1
        mode = None if multiple_keys else self.state.get("yubikey_mode")
        if multiple_keys:
            layout.addWidget(label("You will connect each registered YubiKey in turn. The password changes only after every key is verified."))
        if mode == "pin":
            pin.setAccessibleName("YubiKey PIN")
            form.addRow("YubiKey PIN", pin)
        if mode:
            layout.addWidget(label("Touch your enrolled YubiKey when prompted to keep YubiKey unlocking."))
        layout.addLayout(form)
        error = label()
        layout.addWidget(error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Change password")
        layout.addWidget(buttons)
        def submit():
            if self.busy:
                error.setText("A refresh is in progress. Try Change password again shortly.")
            elif not current.text():
                error.setText("Enter your current master password.")
            elif len(new.text()) < 12:
                error.setText("Use at least 12 characters for the new master password.")
            elif new.text() != confirm.text():
                error.setText("New master passwords do not match.")
            elif new.text() == current.text():
                error.setText("Choose a different master password.")
            elif mode == "pin" and not pin.text():
                error.setText("Enter your YubiKey PIN.")
            else:
                dialog.accept()
        buttons.accepted.connect(submit)
        buttons.rejected.connect(dialog.reject)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            fields = {"password": current.text(), "new_password": new.text(), "pin": pin.text() or None}
        finally:
            for field in (current, new, confirm, pin):
                field.clear()
            self.master_dialog = None
            dialog.deleteLater()
        self.note.setText("Touch your YubiKey to change the master password." if mode else "Changing master password…")
        def changed(_):
            self.note.setText("Master password changed. Unlock with your new password or enrolled YubiKey.")
            self.refresh()
        if multiple_keys:
            self.work("change-master-begin", self.next_master_key, password=fields["password"], new_password=fields["new_password"])
        else:
            self.work("change-master", changed,
                      touch="Touch it once to keep YubiKey unlocking with the new password." if mode else None, **fields)

    def next_master_key(self, progress):
        if progress["done"]:
            self.note.setText("Master password changed. All registered YubiKeys were preserved. Vault locked.")
            self.refresh()
            return
        key = progress["key"]
        dialog = self.master_dialog = QDialog(self)
        dialog.setWindowTitle("Verify YubiKey for password change")
        layout = QVBoxLayout(dialog)
        layout.addWidget(label(f'Key {progress["number"]} of {progress["total"]}: {key["name"]}'))
        layout.addWidget(label("Connect only this key, then continue and touch it when flashing. Cancelling leaves the current password unchanged."))
        pin = password_field()
        pin.setAccessibleName("YubiKey PIN")
        if key["mode"] == "pin":
            layout.addWidget(label("Existing FIDO2 PIN for this key"))
            layout.addWidget(pin)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Continue")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        self.poll_timer.stop()
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            entered_pin = pin.text() or None
        finally:
            pin.clear()
            self.master_dialog = None
            dialog.deleteLater()
            if not self.closed:
                self.poll_timer.start()
        if accepted:
            self.note.setText("Touch " + key["name"] + " when it flashes.")
            self.work("change-master-next", self.next_master_key,
                      touch="Touch " + key["name"] + " once to keep it working with the new password.",
                      key_id=key["id"], pin=entered_pin)
        else:
            self.note.setText("Password change cancelled. Current password unchanged.")
            self.work("yubikey-cancel", lambda _: self.refresh())

    def reload_entries(self, select_name=None):
        revision = self.editor_revision
        def loaded(entries):
            self.buttons_loaded = False
            select_saved = select_name is not None and revision == self.editor_revision
            restore_name = select_name if select_saved else self.selected_name()
            self.table.blockSignals(True)
            self.table.setRowCount(0)
            for entry in entries:
                row = self.table.rowCount()
                self.table.insertRow(row)
                item = QTableWidgetItem(entry["name"])
                item.setData(Qt.ItemDataRole.UserRole, entry.get("comment", ""))
                backend = entry.get("typing_backend", "desktop")
                item.setData(Qt.ItemDataRole.UserRole + 1, backend)
                serial_layout = entry.get("serial_layout", "se")
                item.setData(Qt.ItemDataRole.UserRole + 2, serial_layout)
                item.setToolTip("Type using: " + ("Desktop keyboard" if backend == "desktop"
                                                else "USB serial keyboard — " + SERIAL_LAYOUTS.get(serial_layout, serial_layout)))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, 0, item)
                enter_item = QTableWidgetItem()
                enter_item.setFlags((enter_item.flags() & ~Qt.ItemFlag.ItemIsEditable) | Qt.ItemFlag.ItemIsUserCheckable)
                enter_item.setCheckState(Qt.CheckState.Checked if entry["enter"] else Qt.CheckState.Unchecked)
                enter_item.setData(Qt.ItemDataRole.UserRole, entry["enter"])
                enter_item.setToolTip("Press Enter after typing this password")
                enter_item.setData(Qt.ItemDataRole.AccessibleTextRole, "Press Enter after typing this password")
                self.table.setItem(row, 1, enter_item)
                self.table.setItem(row, 2, QTableWidgetItem(entry.get("comment", "")))
                keyboard_item = QTableWidgetItem("PC" if backend == "desktop" else "USB")
                keyboard_item.setFlags(keyboard_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                keyboard_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                keyboard_item.setToolTip(item.toolTip() + ". Change Type using in the editor and save.")
                keyboard_item.setData(Qt.ItemDataRole.AccessibleTextRole, item.toolTip())
                self.table.setItem(row, 3, keyboard_item)
                copy_button = QToolButton()
                copy_button.setAutoRaise(True)
                copy_button.setText("⧉")
                copy_button.setIcon(QIcon.fromTheme("edit-copy"))
                copy_button.setAccessibleName("Copy password for " + entry["name"])
                copy_button.setToolTip("Copy this saved password (cleared after 30 seconds)")
                copy_button.clicked.connect(lambda checked=False, name=entry["name"]: self.access_password("copy", name))
                self.table.setCellWidget(row, 4, copy_button)
                if entry["name"] == restore_name:
                    self.table.selectRow(row)
            self.table.blockSignals(False)
            self.delete_button.setEnabled(self.selected_name() is not None)
            if select_saved and self.selected_name() == select_name:
                self.select()
            elif self.editing_name is not None and not any(entry["name"] == self.editing_name for entry in entries):
                self.editing_name = None
                self.update_password_hint()
            self.reload_history()
        self.work("list", loaded)

    def edit_table_entry(self, item):
        if item.column() not in (1, 2) or self.state is None or self.state["locked"]:
            return
        name = self.table.item(item.row(), 0).text()
        settings = {"comment": self.table.item(item.row(), 2).text(),
                    "enter": self.table.item(item.row(), 1).checkState() == Qt.CheckState.Checked}
        self.pending_table_edits[name] = settings
        if self.name.text() == name:
            self.comment.setText(settings["comment"])
            self.enter.setChecked(settings["enter"])
        self.note.setText("Saving password settings…")
        self.save_pending_table_edits()

    def save_pending_table_edits(self):
        if not self.pending_table_edits or self.busy:
            return
        if self.closed or self.close_requested or self.state is None or self.state["locked"]:
            self.pending_table_edits.clear()
            return
        name, settings = self.pending_table_edits.popitem()
        def saved(_):
            self.table.blockSignals(True)
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item.text() == name:
                    item.setData(Qt.ItemDataRole.UserRole, settings["comment"])
                    self.table.item(row, 1).setData(Qt.ItemDataRole.UserRole, settings["enter"])
            self.table.blockSignals(False)
            self.note.setText("Password settings saved.")
        self.table_edit_inflight = True
        self.work("put", saved, name=name, secret=None, **settings)

    def reload_history(self):
        if self.state is None or self.state["locked"]:
            return
        def loaded(events):
            if events == self.history_snapshot:
                return
            self.history_table.setRowCount(0)
            results = {"typed": "Typed", "failed": "Failed / may be partial", "requested": "Completion unknown", "resync": "3 resync codes generated",
                       "blocked": "Blocked: repeated too soon",
                       "retrieved-for-show": "Retrieved for display", "retrieved-for-copy": "Retrieved for copying"}
            for event in events:
                row = self.history_table.rowCount()
                self.history_table.insertRow(row)
                timestamp = datetime.fromisoformat(event["timestamp"]).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
                name = "HOTP · " + event["name"] if event.get("kind") == "hotp" else event["name"]
                for column, text in enumerate((timestamp, name, results.get(event["result"], event["result"]))):
                    self.history_table.setItem(row, column, QTableWidgetItem(text))
            self.history_snapshot = events
        self.work("history", loaded)

    def selected_name(self):
        rows = self.table.selectionModel().selectedRows()
        return self.table.item(rows[0].row(), 0).text() if rows else None

    def select(self):
        selected = self.selected_name()
        self.delete_button.setEnabled(selected is not None)
        if selected is not None:
            self.editor_changed()
            self.editing_name = selected
            self.name.setText(selected)
            self.secret.clear()
            self.secret.setPlaceholderText("Leave blank to keep saved password")
            self.comment.setText(self.table.item(self.table.currentRow(), 2).text())
            backend = self.table.item(self.table.currentRow(), 0).data(Qt.ItemDataRole.UserRole + 1) or "desktop"
            self.typing_backend.setCurrentIndex(self.typing_backend.findData(backend))
            serial_layout = self.table.item(self.table.currentRow(), 0).data(Qt.ItemDataRole.UserRole + 2) or "se"
            self.serial_layout.setCurrentIndex(self.serial_layout.findData(serial_layout))
            self.enter.setChecked(self.table.item(self.table.currentRow(), 1).checkState() == Qt.CheckState.Checked)
            self.update_password_hint()
        else:
            self.clear_password_editor()

    def clear_password_editor(self):
        self.editor_changed()
        self.editing_name = None
        self.name.clear()
        self.secret.clear()
        self.comment.clear()
        self.typing_backend.setCurrentIndex(0)
        self.serial_layout.setCurrentIndex(0)
        self.enter.setChecked(False)
        self.update_password_hint()

    def update_password_hint(self):
        existing = self.editing_name is not None
        self.save_button.setEnabled(existing)
        self.secret.setPlaceholderText("Leave blank to keep saved password" if existing else "Enter a password to save")

    def editor_changed(self, *unused):
        self.hide_password()
        self.pending_secret_action = None
        self.editor_revision += 1
        self.pending_save_revision = None

    def toggle_password_visibility(self):
        if self.reveal_timer.isActive():
            self.hide_password()
        else:
            self.access_password("show")

    def access_password(self, purpose, saved_name=None):
        if self.state is None or self.state["locked"] or self.close_requested or self.pending_lock is not None:
            return
        if self.busy:
            if self.command in BACKGROUND_COMMANDS:
                self.pending_secret_action = (self.editor_revision, purpose, saved_name)
            else:
                self.note.setText("An operation is in progress. Try again shortly.")
            return
        # A row's Copy button always uses that row's saved password, never a draft.
        draft = self.secret.text() if saved_name is None and not self.revealed_saved else ""
        name = saved_name if saved_name is not None else self.editing_name
        if draft:
            self.deliver_password(purpose, draft)
        elif name is not None:
            revision = self.editor_revision
            def received(secret):
                if (revision == self.editor_revision and self.state and not self.state["locked"]
                        and not self.close_requested):
                    self.deliver_password(purpose, secret, saved=True)
            self.work("get-secret", received, name=name, purpose=purpose)
        else:
            self.note.setText("Select a saved password or enter a password first.")

    def deliver_password(self, purpose, secret, *, saved=False):
        if purpose == "copy":
            data = QMimeData()
            data.setText(secret)
            self.clipboard_token = uuid.uuid4().hex.encode("ascii")
            data.setData(CLIPBOARD_MARKER, self.clipboard_token)
            data.setData("x-kde-passwordManagerHint", b"secret")
            QApplication.clipboard().setMimeData(data)
            self.clipboard_timer.start()
            self.note.setText("Password copied. Clipboard clears after 30 seconds or when the vault locks.")
            return
        self.hide_password()
        self.revealed_saved = saved
        if saved:
            blocked = self.secret.blockSignals(True)
            self.secret.setText(secret)
            self.secret.blockSignals(blocked)
            self.secret.setReadOnly(True)
        self.secret.setEchoMode(QLineEdit.EchoMode.Normal)
        self.show_secret_button.setText("Hide")
        self.show_secret_button.setAccessibleName("Hide password")
        self.show_secret_button.setToolTip("Hide now. A fetched password is cleared; an unsaved password stays masked.")
        self.reveal_timer.start()

    def hide_password(self):
        self.reveal_timer.stop()
        if self.revealed_saved:
            self.revealed_saved = False
            blocked = self.secret.blockSignals(True)
            self.secret.clear()
            self.secret.blockSignals(blocked)
        self.secret.setReadOnly(False)
        self.secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.show_secret_button.setText("Show")
        self.show_secret_button.setAccessibleName("Show password")
        self.show_secret_button.setToolTip("Show for 10 seconds. A fetched password is cleared afterward; an unsaved password stays masked.")

    def clear_copied_password(self):
        self.clipboard_timer.stop()
        if self.clipboard_token is not None:
            clipboard = QApplication.clipboard()
            # KDE may synchronize a copied secret to the primary selection.
            modes = [QClipboard.Mode.Clipboard]
            if clipboard.supportsSelection():
                modes.insert(0, QClipboard.Mode.Selection)
            owned = []
            for mode in modes:
                data = clipboard.mimeData(mode)
                if data is not None and bytes(data.data(CLIPBOARD_MARKER)) == self.clipboard_token:
                    owned.append(mode)
            for mode in owned:
                clipboard.clear(mode)
            self.clipboard_token = None

    def new_password(self):
        self.save(create=True)

    def clear_form(self):
        if self.state is None or self.state["locked"] or self.close_requested:
            return
        self.table.clearSelection()
        self.table.setCurrentItem(None)
        self.clear_password_editor()
        self.delete_button.setEnabled(False)
        self.note.setText("Enter a unique name and password, then click New to create it.")
        self.name.setFocus()

    def confirm_action(self, title, text):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(text)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        # A status request starting while this dialog is open would mark the window
        # busy, and the command the user just confirmed would be dropped unsent.
        polling = self.poll_timer.isActive()
        self.poll_timer.stop()
        try:
            return dialog.exec() == QMessageBox.StandardButton.Yes
        finally:
            dialog.deleteLater()
            if polling and not self.closed:
                self.poll_timer.start()

    def save(self, *, create=False):
        if self.state is None or self.state["locked"] or self.close_requested:
            return
        # Revealing a stored value must never turn it into a replacement or draft.
        self.hide_password()
        if self.busy:
            if self.command in BACKGROUND_COMMANDS and self.pending_lock is None and not self.close_requested:
                self.pending_save_revision = (self.editor_revision, create)
                self.note.setText("Creating entry when the refresh finishes…" if create else "Saving changes when the refresh finishes…")
            else:
                self.note.setText("An operation is in progress. Your changes are still here; try again shortly.")
            return
        name, secret = self.name.text(), self.secret.text()
        original_name = None if create else self.editing_name
        if not create and original_name is None:
            self.note.setText("Use New to create an entry, or select an existing entry to update with Save.")
            return
        existing = [self.table.item(row, 0).text() for row in range(self.table.rowCount())]
        if original_name != name and name in existing:
            self.note.setText("A password with that name already exists. Choose a different name.")
            return
        if original_name is None and not secret:
            self.note.setText("Enter a password for the new entry.")
            return
        if original_name is not None and secret and not self.confirm_action(
                "Replace password?", f"Replace the saved password named {original_name or name}?"):
            return
        def saved(_):
            self.secret.clear()
            self.editing_name = name
            renamed = original_name is not None and original_name != name
            self.note.setText("Password renamed. Button assignments updated; direct commands using the old name need updating."
                              if renamed else "Password created." if create else "Changes saved.")
            self.reload_entries(select_name=name)
        self.work("put", saved, name=name,
                  secret=None if original_name is not None and not secret else secret,
                  enter=self.enter.isChecked(), comment=self.comment.text(), original_name=original_name,
                  create_only=original_name is None, typing_backend=self.typing_backend.currentData(),
                  serial_layout=self.serial_layout.currentData())

    def update_serial_controls(self):
        visible = self.typing_backend.currentData() == "serial"
        self.serial_controls.setVisible(visible)
        self.serial_layout_label.setVisible(visible)

    def check_serial(self):
        if self.busy:
            self.note.setText("An operation is in progress. Try Check USB again shortly.")
            return
        def checked(info):
            status = "connected" if info["connected"] else "not connected to the receiving computer"
            caps = " Turn Caps Lock off before typing." if info["caps_lock"] else ""
            self.note.setText(f"USB keyboard {status} on {info['port']}, {info['baud']} baud. No keys sent.{caps}")
        self.work("serial-probe", checked)

    def refresh_serial_ports(self):
        if self.busy:
            self.note.setText("An operation is in progress. Try Refresh ports again shortly.")
            return
        selected = self.serial_port.currentText()
        def refreshed(info):
            self.serial_port.clear()
            self.serial_port.addItem("auto")
            for item in info["ports"]:
                self.serial_port.addItem(item["port"])
            self.serial_port.setCurrentText(selected)
            self.note.setText("USB port list refreshed. Select a port and click Save port. No keys sent.")
        self.work("serial-ports", refreshed)

    def save_serial_port(self):
        if self.busy:
            self.note.setText("An operation is in progress. Try Save port again shortly.")
            return
        port = self.serial_port.currentText().strip()
        def saved(_):
            self.state["serial_port"] = port
            self.serial_port.setCurrentText(port)
            self.note.setText("USB keyboard port saved. Check USB to verify the connection without typing.")
        self.work("serial-port", saved, port=port)

    def delete(self):
        name = self.selected_name()
        if self.busy or name is None:
            return
        if self.confirm_action("Delete password?", f"Delete {name}?"):
            def deleted(_):
                self.clear_form()
                self.reload_entries()
            self.work("delete", deleted, name=name)

    def sync_timeout_controls(self, seconds):
        self.disable_idle_lock.setChecked(seconds == 0)
        if seconds:
            self.timeout.setValue(seconds)

    def set_timeout(self):
        if self.state is None or self.state["locked"] or self.close_requested:
            return
        self.pending_timeout = 0 if self.disable_idle_lock.isChecked() else self.timeout.value()
        self.note.setText("Saving idle auto-lock setting…")
        self.save_pending_timeout()

    def save_pending_timeout(self):
        if self.pending_timeout is None or self.busy:
            return
        if self.closed or self.close_requested or self.state is None or self.state["locked"]:
            self.pending_timeout = None
            return
        seconds, self.pending_timeout = self.pending_timeout, None
        def saved(_):
            self.state["timeout"] = seconds
            self.sync_timeout_controls(seconds)
            setting = "disabled" if seconds == 0 else f"set to {seconds} seconds"
            self.note.setText(f"Idle auto-lock {setting}. Screen locking still locks the vault.")
        self.work("timeout", saved, seconds=seconds)

    def set_repeat_block(self):
        if self.state is None or self.state["locked"] or self.close_requested:
            return
        self.pending_repeat_block = round(self.repeat_block.value(), 1)
        self.note.setText("Saving repeat block…")
        self.save_pending_repeat_block()

    def save_pending_repeat_block(self):
        if self.pending_repeat_block is None or self.busy:
            return
        if self.closed or self.close_requested or self.state is None or self.state["locked"]:
            self.pending_repeat_block = None
            return
        seconds, self.pending_repeat_block = self.pending_repeat_block, None
        def saved(_):
            self.state["repeat_block"] = seconds
            self.note.setText(f"The same password or token is not typed again within {seconds:g} seconds."
                              if seconds else "Repeat block is off.")
        self.work("repeat-block", saved, seconds=seconds)

    def prepare(self):
        if self.busy:
            return
        if self.state and self.state["keyboard_ready"]:
            def disabled(_):
                self.note.setText("Desktop keyboard access disabled.")
                self.refresh()
            self.work("disable-keyboard", disabled)
            return
        self.note.setText("Approve the desktop keyboard-access dialog, then focus your terminal before using a password button.")
        def prepared(_):
            self.note.setText("Keyboard ready. Focus your terminal before pressing a password button.")
            self.refresh()
        self.work("prepare", prepared)

    def closeEvent(self, event):
        if self.closed:
            event.accept()
            return
        event.ignore()
        self.close_requested = True
        self.pending_save_revision = None
        self.clear_password_fields()
        if self.hotp_export_dialog:
            self.hotp_export_dialog.reject()
        self.cancel_yubikey()
        if not self.busy:
            self.lock_before_close()

    def present(self):
        """Bring the window back when the app is opened a second time."""
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def lock_before_close(self):
        self.work("lock", lambda _: self.finish_close())

    def finish_close(self):
        self.closed = True
        self.poll_timer.stop()
        self.completion_timer.stop()
        self.clear_password_fields()
        self.close_touch_prompt()
        if self.alert_box is not None:
            self.alert_box.close()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.close()


def create_application(argv=None):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Prefer native Wayland; respect explicit offscreen/X11 choices for tests.
    if os.environ.get("WAYLAND_DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "wayland")
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("Deck Vault")
    app.setDesktopFileName("local.deck-vault")
    app.setOrganizationName("Deck Vault")
    return app


class Bridge(QObject):
    """Carries requests from the agent thread to the GUI thread."""
    show_requested = Signal()


def run():
    application = create_application()
    bridge = Bridge()
    host = HostedAgent(bridge.show_requested.emit)
    try:
        hosting, problem = host.start(), None
    except (VaultError, OSError) as error:
        hosting, problem = False, str(error)
    if not hosting:
        if problem is None:
            try:
                rpc("show")  # Already open: bring that window forward instead.
                return
            except (VaultError, OSError) as error:
                problem = f"Another Deck Vault agent is already running, and it has no window to show ({error}) Stop it, then open Deck Vault again."
        QMessageBox.critical(None, "Deck Vault", problem)
        raise SystemExit(1)
    try:
        window = App()
        window.host = host
        bridge.show_requested.connect(window.present)
        window.show()
        application.exec()
        window.deleteLater()
        application.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    finally:
        host.close()
