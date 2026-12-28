# Deck Vault

A small Linux password app with a Qt 6/PySide6 GUI, CLI, and OpenDeck buttons. The
GUI runs natively on Wayland in KDE and GNOME sessions. OpenDeck integration targets
the 15-button Stream Deck MK.2. Passwords are typed into the
**currently focused window**. Focus a terminal password prompt before pressing a
password button. Enter is optional for each entry and can be overridden in the CLI.

> **Not an audited password manager.** Deck Vault is a small personal utility that
> has not been independently reviewed. Read
> [Storage and trust boundary](#storage-and-trust-boundary) before trusting it with
> real credentials.

<p align="center">
  <img src="docs/stream-deck.svg" alt="The Deck Vault profile on a 15-key Stream Deck: Duo HOTP, Open Vault and Lock Vault on the middle row, Pass 1 to 5 on the bottom row" width="54%">
  &nbsp;&nbsp;
  <img src="docs/gui.png" alt="The Deck Vault window in a dark theme with the Passwords tab open, showing four example entries" width="30%">
</p>

## Packages and GitHub releases

The GitHub workflow in `.github/workflows/release.yml` builds two native packages:
an RPM for **Fedora 45** and a `.deb` for **Ubuntu 26.04 LTS**. Each build runs the
full test suite and checks the installed CLI, Qt initialization, and the
windowless agent. Each package is then installed beside GNOME Shell, without any
KDE packages, and checked in a real headless GNOME session (see below).
Pull requests, pushes to `main`/`master`, and manual runs build and test the
packages without publishing a release. Pushing a version tag such as `v0.1.1`
also creates a GitHub Release with the tested RPM, source RPM and `.deb`, the
source archive, and `SHA256SUMS`. The tag must match `project.version` in
`pyproject.toml`. The tests, the installation checks and the GNOME session checks
must all pass before publication. Build
artifacts have separate checksums; the release job verifies and combines them.

To publish a release:

```sh
# Commit the desired project.version and source changes first.
git tag v0.1.1
git push origin v0.1.1
```

No separate GitHub token is needed: the release job uses GitHub's built-in token
with `contents: write`. Tags publish automatically; use a manual workflow run
to try a build first. Each published version needs a new version number and tag;
the workflow does not overwrite existing releases.

Download the package for your distribution from Releases. Neither contains
compiled code, but each is built for one release and is **not** portable to
distributions with a different Python version.

On Fedora 45:

```sh
sudo dnf install ./deck-vault-0.1.1-1.fc45.noarch.rpm
deck-vault gui
```

On Ubuntu 26.04 LTS:

```sh
sudo apt install ./deck-vault_0.1.1-1+ubuntu26.04_all.deb
deck-vault gui
```

Both packages install `/usr/bin/deck-vault`, the Python modules, and a Deck Vault
application-menu launcher. Distribution repositories supply the dependencies,
including Qt/PySide6 and a KDE or GNOME portal backend. Nothing is downloaded
from PyPI, no checkout or `.venv` is needed, and installing does not require
switching desktop. OpenDeck is installed separately. Packages are currently
unsigned; the release includes SHA-256 checksums, not a signing key.

Older Ubuntu releases are not supported: 24.04 LTS has no PySide6 package, and
its libei and desktop portal are too old.

Enterprise Linux 10 is not a target at present: the YubiKey library
(`python3-fido2`) is not packaged for it, in the distribution or in EPEL 10.

Desktop input needs a Wayland session with a RemoteDesktop portal supporting EIS.
Lock monitoring supports KDE's ScreenSaver service and GNOME's ScreenSaver /
ScreenShield services. Missing or failed lock-state checks disable typing; a
screen-lock service restart locks the vault. Container checks exercise these
paths with simulated desktop and hardware boundaries.

GNOME is additionally checked against the real thing, on Fedora 45 (GNOME 51) and
on Ubuntu 26.04 (GNOME 50). `scripts/gnome_session_check.py` starts GNOME Shell
headless in the CI container and verifies that Deck Vault finds GNOME's screen lock, that locking the screen
locks the vault, that nothing can be read while the screen is locked, that typing
is refused without keyboard permission, and that GNOME's portal accepts Deck
Vault's identity and offers keyboard access. GNOME Shell only enables its screen
lock when it finds a login manager and GDM, so the container stands in for those
two with python-dbusmock; GNOME Shell, its lock and its portal are real. KDE has
no such session check yet.

Physical Stream Deck, YubiKey, USB typing, and the permission dialogs (and
therefore real typing) still need testing on each actual desktop; a successful
build alone does not establish those integrations.

Existing vault data in `~/.local/share/deck-vault` is preserved. Installation and
removal do not change OpenDeck profiles or start/stop a running vault. When moving
from a source checkout, save your edits and close Deck Vault before opening the
installed version. After a package update, close and reopen Deck Vault to run the
new version. Change only your Deck
Vault OpenDeck actions to use `/usr/bin/deck-vault`, keeping their arguments
(`type-slot 1` through `type-slot 5`, `gui`, `lock`, or `hotp-type NAME`). A previous
user launcher at `~/.local/share/applications/local.deck-vault.desktop` overrides
the packaged launcher; update its `Exec` to `/usr/bin/deck-vault gui`. Also remove
or update a previous `~/.local/bin/deck-vault` symlink if it still targets the
checkout. Back up those files before changing them.

For local builds, install the build dependencies listed in the workflow, then run
`python3 scripts/build_rpm.py` on Fedora or `python3 scripts/build_deb.py` on
Ubuntu. Assets are written to `dist/`. The source archive
uses an explicit allowlist of source, tests, packaging and workflow files; it
excludes local vaults, tooling state, credentials, caches, and the virtualenv.
With `build_rpm.py`, `--source-only` builds just the source archive and checksums.

## Run

A source checkout runs on the system Python with the distribution's own packages;
no virtual environment or PyPI download is needed. On Fedora:

```sh
sudo dnf install python3-pyside6 python3-cryptography python3-fido2 python3-gobject \
    qt6-qtwayland libei libxkbcommon xkeyboard-config
```

On Ubuntu 26.04:

```sh
sudo apt install python3-pyside6.qtcore python3-pyside6.qtgui python3-pyside6.qtwidgets \
    python3-cryptography python3-fido2 python3-gi gir1.2-glib-2.0 qt6-wayland \
    libei1 libxkbcommon0 xkb-data
```

This needs PySide6 6.8 or later, Python-FIDO2 2.0 or later, and libei 1.4 or
later. Vault data is stored separately from the checkout, in
`~/.local/share/deck-vault`.

If your distribution does not package a recent enough PySide6, create a `.venv`
in the checkout instead. The launcher uses it automatically when it exists,
including when started from OpenDeck or the application menu:

```sh
uv venv --system-site-packages --python /usr/bin/python3 .venv
uv pip install --python .venv/bin/python -e .
```

Recreate that environment after a system upgrade that changes the Python version;
otherwise startup can fail with `ModuleNotFoundError: No module named 'PySide6'`.

Start the GUI:

```sh
./deck-vault gui
```

When `WAYLAND_DISPLAY` is set, the GUI selects Qt's native `wayland` platform.
An explicit `QT_QPA_PLATFORM` setting takes precedence (for example `offscreen`
for tests). Both the GUI and input backend run natively on Wayland; neither needs
Tkinter, X11, or `xmodmap`.

Create a vault with a master password of at least 12 characters. Save any number
of passwords using unique names. The **Buttons** tab assigns any saved password to
**Pass 1–5**; click **Save button assignments** to apply.
Choose **Unassigned** to make a button type nothing. Assignments are encrypted
inside the vault, and unused passwords remain available in the manager.

To change the master password, unlock the vault and open **Settings → Change master
password…**. Enter the current password, then enter and confirm a new one of at
least 12 characters. Entries, settings, button assignments, HOTP counters, and
history are preserved. Each enrolled YubiKey must be connected and touched (with its
own PIN if configured) so its access can be preserved. With multiple keys, the app
prompts for them one at a time. Nothing is saved until all keys have been verified;
cancelling, a failed key, or locking the vault leaves the current password unchanged.
The vault locks after the change.
The CLI equivalent is `./deck-vault change-master`, which uses hidden prompts;
passwords are never supplied as command-line arguments.

The checkbox controls whether Enter is pressed after typing. Fill in a unique name,
password, and settings, then click **New** to create a separate entry. This works
with another entry selected too; New never updates or renames that entry.
Use **Save** to update the selected entry, including its name and settings.
**Clear** clears the selection and form without saving. After unlocking, the editor
starts blank. If a background refresh is running, New or Save waits for it to finish.
Changing the draft, clearing the form, or locking the vault cancels that pending action.
New entries require a password and an unused name; they cannot overwrite an existing
entry. Deleting an entry resets the editor so you can create another immediately.
You can also deselect by clicking the selected password name again, clicking empty
table space, or pressing Escape while the table has focus. This clears the editor.
Each password can also have a comment, encrypted with the vault. Select an entry to edit its comment
or Enter setting and save; leave the password field blank to keep its password.
Enter a new password only when replacing it. Comments are never typed by buttons.
**Show** displays the entered password, or retrieves the selected saved password
when the field is empty, directly in the password field for **10 seconds**.
Fetched passwords are read-only while shown and are cleared afterward; they do
not become edits when you click Save. **Hide** clears the fetched value immediately
so you can enter a replacement. Unsaved passwords are masked again instead of
discarded. **Copy** beside the field uses the
same rule. The compact **⧉** button in each table row always copies that row's saved
password without changing your selection or draft. Saved-password retrievals are
recorded as **Retrieved for display** or **Retrieved for copying** in Usage log;
the password itself is never logged. Revealed passwords are also hidden on editor
changes or vault lock. The clipboard is cleared after 30 seconds or on lock, unless
you have copied something else since. Copies are marked as secrets for KDE's
clipboard manager; clearing cannot remove copies already retained by other apps.
Each password also has a **Type using** choice. **Desktop keyboard** is the default.
**USB serial keyboard** sends keystrokes through
the connected CH9329 adapter. Choose **USB layout** (Swedish or US English) to match
the receiving computer, then click **Save**. The device and layout choices
are encrypted with the entry and follow edits and renames. **Check USB** queries
connection and Caps Lock status without typing. USB failures never fall back to
desktop input.
The compact **⌨** table column shows **PC** or **USB** beside the Enter checkbox;
hover for the full keyboard type. Enter remains the rightmost column.
To rename an entry, select it, change **Name**, and click **Save**. Leave
the password field blank to keep its password. Renaming refuses names already in
use. Button assignments follow renames automatically. Any manually configured
`type NAME` commands still need updating; historical usage events retain the name
used at the time. Deleting a password also clears its button assignments.
The compact **↵** column uses checkboxes for Enter after typing; hover over the
header or a checkbox for an explanation. Changes save immediately. The Comment
column fills the remaining space, even in a narrow window. Drag column borders
to adjust widths; double-click a comment and press Enter to save it immediately.
The CLI supports `put NAME --comment` and `comment NAME`, both with hidden comment
prompts; `list` shows comments while the vault is unlocked.

The page selectors wrap into two rows in a narrow window and return to one row
when there is enough width.

For desktop input, click **Enable keyboard** and approve your desktop's keyboard-access dialog.
The app registers as `local.deck-vault` through the host portal registry before
requesting access, so the portal uses the installed **Deck Vault** desktop launcher name
even when started from VS Code or OpenDeck. This requires a portal with the host
registry interface; registration failure stops the permission request.
The button then becomes **Disable keyboard**, which closes the desktop input session.
USB serial typing and vault locking are independent of this toggle. The CLI equivalent
for disabling access is `./deck-vault disable-keyboard`. Desktop input uses the
[XDG RemoteDesktop portal](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.RemoteDesktop.html)
with keyboard access only, without screen capture or clipboard access. Input is
sent through the portal's EIS connection using libei, with a compositor-provided
keyboard map and explicit key presses/releases. Each event is acknowledged before
the next one is sent. The private virtual keyboard releases held keys on errors
or disconnect. The older `NotifyKeyboardKeysym` path is not used. Permission
is held until Deck Vault is closed. The typing command never opens a permission
dialog, avoiding focus changes while a password is being typed. If the desktop ends the
session, enable keyboard access again.

Deck Vault is a single process. The window holds the unlocked key and the keyboard
permission, and the Stream Deck buttons and CLI commands talk to it over a private
socket. Closing the window locks the vault, releases the keyboard permission and
ends the process; nothing keeps running in the background, and nothing is started
when a button is pressed. Leave the window open or minimized to use the Stream
Deck. Opening Deck Vault while it is already running brings the existing window
forward. If the app is not running, buttons and commands report that instead of
typing.
The **Lock** button, CLI lock, desktop lock, and idle timeout also lock the vault.
Default idle timeout: 300 seconds. Polling status does not extend it. Unlocking,
editing and successful typing reset the timer. Suspend time counts toward timeout.
To disable the inactivity timeout, check **Disable idle auto-lock** (saved
immediately), or run `./deck-vault timeout 0`. Uncheck it to re-enable the timer;
use **Set** to save a different duration. This setting is saved in the vault. Screen locking
still locks the vault, even with idle auto-lock disabled and keyboard access off.

A bouncing or double-pressed button would otherwise type a password twice, since
presses made during typing wait in line. After a password or HOTP token is typed,
a request for the same one is therefore refused for 2 seconds, counted from the end
of typing; other passwords are not held back. Change the time under **Block repeated
typing for** (0 to 60 seconds, **Off** at 0) or with `./deck-vault repeat-block 1.5`.
A blocked token keeps its counter. This setting is saved in the vault.

## CLI

```sh
./deck-vault init                  # Hidden master-password prompts
./deck-vault unlock
./deck-vault yubikey-enroll --name Daily --mode touch  # Adds a key; preserves existing keys
./deck-vault yubikey-enroll --name Backup --mode pin
./deck-vault yubikey-list               # IDs, labels and modes; available while locked
./deck-vault yubikey-unlock --key KEY_ID # Choose an ID from yubikey-list
./deck-vault yubikey-remove --key KEY_ID # Remove just this registration; vault must be unlocked
./deck-vault yubikey-cancel             # Cancel a pending touch prompt
./deck-vault put password-1        # Hidden saved-password prompt; no Enter
./deck-vault put password-2 --enter
./deck-vault prepare               # Desktop keyboard permission; once per app session
./deck-vault type password-1
./deck-vault type password-2 --no-enter
./deck-vault type password-1 --enter
./deck-vault list                  # Names and Enter settings only
./deck-vault history               # Latest 200 retrievals, newest first
./deck-vault history --limit 20
./deck-vault timeout 600
./deck-vault repeat-block 2        # Same password not typed again within 2 seconds; 0 turns it off
./deck-vault lock
./deck-vault status
./deck-vault --version             # Also shown at the bottom of the Settings page
./deck-vault delete password-3
```

Every command except `gui` and `agent` talks to the running app. For terminal-only
use, `./deck-vault agent` runs the same vault in the foreground without a window;
stop it with Ctrl+C, which locks the vault. It cannot run alongside the window.

Do not put passwords in command arguments. The CLI prompts without echo and has no
command for printing saved secrets to stdout. `type` sends keystrokes; it does not
pipe password text to the shell. The focused application controls whether typed
characters are echoed or saved in terminal history. Newlines, tabs, escape codes
and other control characters are rejected in saved passwords.

## USB serial keyboard

The CH9329 driver uses its command-mode protocol at 9600 baud, address 0, 8N1.
Open **Settings → USB keyboard port**, click **Refresh ports**, choose a port (or
enter a `/dev/` path), and click **Save port**. This choice is encrypted in the vault
and applies to all USB passwords. **Check USB** shows the actual port and connection
status without typing. Prefer `/dev/serial/by-id/` paths so the choice survives
changes to `ttyUSB` numbering; the list uses those aliases when available, then
`/dev/serial/by-path/`, then `ttyUSB`/`ttyACM` paths.

The default, **auto**, detects a single WCH/CH9329 adapter candidate each time USB
input is used. No candidates or multiple candidates stop the operation and ask you
to select a port. WCH serial bridges are also used by other devices: detection is
only a candidate match, and the CH9329 protocol response is checked before sending
keys. Port discovery itself never opens devices or sends commands. Other serial
adapters can be selected manually. A selected port never falls back to another port.
The desktop keyboard permission dialog
is not required for this output; KDE or GNOME screen-lock monitoring remains required.
Set `DECK_VAULT_SERIAL_PORT` or `DECK_VAULT_SERIAL_BAUD` (9600 or 115200) in the
environment before starting Deck Vault if your adapter uses different settings.
A saved port choice (including `auto`) takes precedence over the port environment
variable; without a saved choice, that variable is used.
The app does not reset, reconfigure, or flash the adapter.

The protocol follows [WCH's CH9329 specification](https://www.wch.cn/uploads/file/20190508/1557278355473027.pdf).
Each press and release must be acknowledged. The full password is checked against
the selected layout before any key reports are sent. Swedish accents, AltGr and
dead-key punctuation are supported; unavailable characters (such as emoji) are
rejected. USB typing is limited to 500 key presses, counting dead-key sequences and
optional Enter, and stops after 75 seconds. Desktop typing retains its existing
limits.

Swedish USB typing enters `^` with the accent key followed by an unmodified Space
to finish composition before the next character. Desktop typing keeps its existing
accent handling. For VMware's HTML5 console, verify the receiving layout with
harmless text before typing passwords; the browser and guest can translate keys.

Release physical modifier keys and turn Caps Lock off on the receiving computer.
Caps Lock and USB connection state are checked before each character. Vault lock,
idle expiration, and source-desktop lock stop further typing. Cleanup attempts an
all-keys-up report even on failure. A disconnected adapter may make delivery or
release impossible; failed typing may be partial and is never retried automatically.
Usage history is recorded through the same path as desktop typing. If the adapter
is connected to a different receiving computer, its screen-lock state is not visible
to this app; only the source desktop's lock is monitored.

```sh
./deck-vault serial-ports           # List ports while unlocked; no device writes
./deck-vault serial-port auto       # Or a /dev/serial/by-id/... path; saves choice
./deck-vault serial-probe
./deck-vault put example --keyboard serial --serial-layout se
./deck-vault type example --no-enter
```

`python3 scripts/serial_smoke.py --layout se` opens a dedicated text box
and checks harmless sample text on the physical adapter. It stops if the box loses
focus and never reads the real vault. Use `--layout us` only when the receiving
computer is configured for US English. Use `--port /dev/serial/by-id/...` to select
an adapter for this standalone test; it does not read the vault's saved port choice.

## YubiKey unlocking

Unlock with your master password and open the **YubiKey** tab. Give the key a
name, such as **Backup**, and select **Touch only** (the default) or **PIN + touch**. Connect only the key you
want to add. Enter the master password, then click **Add YubiKey**. Existing keys
remain registered. A password-masked dialog asks for the **existing
FIDO2 PIN already configured on your YubiKey**; this is not a new PIN or your vault
master password. Cancelling the dialog does not contact the key. A large
**Touch your YubiKey now** prompt then stays on screen while the key waits, and
marks the first touch as done when it is time for the second. Touch
the key twice when it flashes: once to create a credential and once to obtain the
encryption secret. If it is not touched within about a minute, the operation stops
and nothing is changed. Lock the vault
and select that key on the lock screen, then use **Unlock with YubiKey** to test it.
With a single registered key, selection is automatic. In touch-only mode, everyday unlocking
does not request a PIN. Anyone holding the enrolled key can unlock a copy of the
vault in that mode. PIN + touch requires both each time.

To remove a key, choose it under **Registered key** and click **Remove selected
YubiKey**; after a confirmation this removes only that registration. It needs an
unlocked vault but not the master password. There is no in-place edit: to change a key's unlock mode or name, remove
it and add it again. Key names and modes are visible while locked; avoid sensitive labels.

The app does not change your key's PIN,
OTP slots, or existing credentials. The key must support FIDO2 `hmac-secret`; a key
configured to always require verification cannot use touch-only mode. Connect only
one YubiKey during these operations. Cancel in the GUI, use Ctrl+C in the CLI, or
run `yubikey-cancel`. Locking the vault or desktop cancels a pending operation.

The implementation uses [Yubico's FIDO2 hmac-secret support](https://developers.yubico.com/python-fido2/)
to derive a credential-specific secret, then HKDF-SHA256 and AES-256-GCM to wrap
the existing vault encryption key separately for each registration. The public credential, selected mode, key ID/name, random
salt, nonce and wrapped key are stored in the vault file; PINs and hardware secrets
are never saved. Changing those enrollment fields invalidates the authenticated
wrapper. Master-password unlocking remains available even if enrollment is damaged
or the key is lost. Removal deletes the current file's wrapper; older backups may
still be unlocked by the previously enrolled key. Removing or re-enrolling does
not rotate the underlying vault encryption key or revoke old backups.

## Duo HOTP

The **HOTP** tab creates software tokens compatible with Duo's **HOTP 6-digit**
import (RFC 4226, HMAC-SHA1, a random 160-bit secret). Unlock the existing vault,
create a token named **duo**, then click **Duo import CSV…** and confirm your master
password. Paste the CSV into Duo → Devices → Hardware Tokens → Import Hardware
Tokens with type **HOTP 6-digit**, import it, then assign the token to your user.
The CSV contains the secret: keep it private and clear any clipboard copy afterward.
The app does not contact Duo or automatically register or assign tokens.

Focus the Duo passcode field and press **Duo HOTP** on row 2, column 1 of the Stream
Deck. Enable keyboard access first. The vault must be unlocked. The HOTP tab's
Enter checkbox and **Set** button control whether Enter follows the code. The
CLI also accepts `--enter` and `--no-enter`. This uses the same Wayland typing
backend as passwords and never copies authentication codes to the clipboard.

```sh
./deck-vault hotp-create duo
./deck-vault hotp-list
./deck-vault hotp-export duo /path/to/new-private-duo.csv
./deck-vault hotp-type duo
./deck-vault hotp-type duo --enter
./deck-vault hotp-resync duo
./deck-vault hotp-delete duo
```

The token secret and next counter are encrypted inside the existing vault. The
counter and usage event are committed together **before** typing. Interrupted or
partially typed codes are consumed, never rolled back. A storage failure locks the
vault and prevents typing. Obvious preflight failures, such as keyboard permission
not yet enabled, do not consume a code. Neither seeds nor codes appear in usage logs.
`hotp-export` requires the master password and writes only a new file with mode
0600; it never prints the secret. `hotp-resync` explicitly displays three codes in
an interactive terminal. Ordinary typing commands print no authentication codes.

If codes stop working, open the token in Duo and choose **Resync Token**. Click
**Resync codes…** in Deck Vault and enter those three codes into Duo in order,
then submit in Duo. This consumes three counters and records a resync event; it
does not reset the local counter. Duo supports this HOTP recovery flow but does
not support TOTP resynchronization. See [Duo's token instructions](https://duo.com/docs/administration-devices#resynchronize-tokens).
Restoring an old vault backup can restore an old counter; resynchronize afterward.
Do not run copies of the same token on multiple computers with independent counters.
Deleting a token locally does not remove its registration in Duo.

## Usage log

The GUI's **Usage log** tab and `deck-vault history` show the latest 200 password
retrievals with timestamp, entry name, and outcome. Timestamps are saved in UTC;
the GUI displays local time. The full history is kept encrypted inside the vault,
and is readable only while unlocked. Password text, the master password, and
keyboard input are never written to the log.

A retrieval is recorded before any typing starts. `typed` means the keyboard
backend completed the input events; it does not claim the target application
accepted a login. `retrieved-for-show` and `retrieved-for-copy` record retrieval
for the GUI's Show and Copy actions, not a successful paste or login.
`failed` may include partial input. `requested` (shown as
**Completion unknown**) means the process or session was interrupted before the
final outcome could be saved. `blocked` means a repeat of something just typed was
refused by the repeat block; nothing was retrieved. Requests rejected while locked
do not retrieve a password and are not logged.

## OpenDeck

Deck Vault has its own OpenDeck profile, **Deck Vault**, which the installer
creates and selects on each Stream Deck:

| | Col 1 | Col 2 | Col 3 | Col 4 | Col 5 |
| --- | --- | --- | --- | --- | --- |
| Row 1 | | | | | |
| Row 2 | Duo HOTP (optional) | | | Open Vault | Lock Vault |
| Row 3 | Pass 1 | Pass 2 | Pass 3 | Pass 4 | Pass 5 |

**Pass 1–5** run `deck-vault type-slot 1` to `type-slot 5`, **Open Vault** runs
`deck-vault gui`, **Lock Vault** runs `deck-vault lock`, and the optional
**Duo HOTP** button runs `deck-vault hotp-type duo`. The installer adds no keys
for switching profiles; change profiles in OpenDeck if you use more than one.

When installed from a source checkout, actions use an absolute path to it, so keep
the checkout in place. In OpenDeck these are **Run Command** actions with the
command in **Key down**, and empty **Key up**. Change assignments in the
**Buttons** tab without editing the OpenDeck profile. No password is stored in the
OpenDeck profile.

CLI equivalents: `deck-vault buttons` lists assignments, `deck-vault assign 1 "Work"`
assigns a password, and `deck-vault assign 1` unassigns it. `deck-vault type-slot 1`
types the assigned password using its Enter setting; `--enter` and `--no-enter`
override that setting for one invocation. These commands require an unlocked vault.

`python3 scripts/install_desktop.py` performs the integration. For each deck it
creates the **Deck Vault** profile with the buttons above and selects it. No other
profile is read or changed. OpenDeck is exited only if something needs writing,
and restarted afterwards. The script also creates `~/.local/bin/deck-vault` and
an application-menu entry. If a later run changes an existing Deck Vault profile,
for example to add the HOTP button, that profile is backed up beside the original
first (`.deck-vault-*.bak`).

Options: `--hotp` also installs the **Duo HOTP** button (`--hotp NAME` for a
token with another name), `--profile NAME` uses a different profile name, and
`--device SERIAL` sets up a single deck. Running the script again is safe: decks
already set up are reported as current, an option such as `--hotp` can be added
later, and a profile you switched to yourself stays selected.

### More than one Stream Deck

The script sets up **every Stream Deck that OpenDeck knows**, for example one at
home and one at work. OpenDeck learns a deck the first time it is connected, so
connect the new deck once, then run the script again. A deck with no Run Command
action of its own borrows the action description from another deck's profile; if
no deck has one, add a single Run Command action in OpenDeck first.

Every deck gets the same profile. Which password each **Pass** button types is
stored in the vault, not in OpenDeck, so the assignments are identical on all
decks. Other actions on your first deck are not copied to the others.

## Storage and trust boundary

The vault is `~/.local/share/deck-vault/vault.json` (or under `XDG_DATA_HOME`). Entry
names, passwords and settings are encrypted together using AES-256-GCM, a random
nonce for each save, and a 256-bit key derived with scrypt (`N=131072, r=8, p=1`) and
a random 16-byte salt. Writes are atomic; vault files have mode 0600 and the vault
directory has mode 0700. Back up the encrypted file and keep your master password.
An enrolled YubiKey provides an alternative unlock method; losing both access
methods makes the vault unrecoverable.

The running app keeps the unlocked key in memory, on a dedicated thread of its
own process. It is never started on demand, so the key exists only while the
window (or `deck-vault agent`) is running, and a crash takes it away. Its Unix
socket is under `$XDG_RUNTIME_DIR/deck-vault`, restricted to your UID and checked
with `SO_PEERCRED`. There is no TCP listener. Processes running as your user can
request typing while unlocked; this is not protection against a compromised user
account or root. Python cannot guarantee secure erasure of freed memory or prevent
all swap exposure. Core dumps are disabled. Locking drops references to the
decrypted data and key. This is a small local utility, not an independently audited
password manager.

Keyboard permission and screen-lock detection require the KDE or GNOME desktop session's
D-Bus services. Without a verifiable unlocked desktop, typing fails closed. The
app inspects the native EIS keyboard map before typing, plans explicit keycodes
and modifiers, and handles Swedish-layout dead-key punctuation such as `^`, backtick and
`~`. Characters absent from the keyboard map (for example some emoji) cause the
entire typing request to fail before sending anything. Test layout changes with
non-secret text.

## Development

The tests run on the system Python too and need `python3-pytest`:

```sh
python3 -m pytest -q
```

Tests cover encryption round trips, wrong keys and modified ciphertext, lock expiry,
control-character rejection, Enter overrides, storage failures, and preservation of
existing OpenDeck actions. `python3 scripts/gui_smoke.py` checks the Qt GUI with an
isolated temporary vault. `python3 scripts/desktop_smoke.py` opens a native Qt typing
test window and requests keyboard permission. Desktop input needs a real KDE or GNOME
session; unit tests never send keyboard input. For isolated manual tests, set `DECK_VAULT_DATA_DIR` and
`XDG_RUNTIME_DIR` to private temporary directories before starting the app or `deck-vault agent`.

## License and author

Copyright © 2026 soundgoof.

Deck Vault is licensed under **GPL-3.0-only** (GNU General Public License,
version 3 only). See [LICENSE](LICENSE) for the full license text. The license is
included in release packages. It is provided without warranty of any kind.
