#!/usr/bin/env python3
"""Regenerate the two pictures shown in the README.

docs/gui.png is a real screenshot of the window in dark mode, rendered without a
display, with a throwaway vault holding made-up entries. docs/stream-deck.svg is a drawing, not a
photo: it shows the Deck Vault profile exactly as the installer lays it out, using
the same labels and colours.
"""
import os
from pathlib import Path
import sys
import tempfile
import time
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DOCS = ROOT / "docs"
ENTRIES = (("Email", "Personal mailbox", False), ("Laptop login", "Types the password and presses Enter", True),
           ("Server console", "Typed through the USB serial keyboard", True), ("Wi-Fi guest", "", False))


def stream_deck():
    from deck_vault.opendeck import desktop_layout
    template = {"action": {"uuid": "com.amansprojects.starterpack.runcommand"}, "settings": {}, "states": [{}]}
    profile = desktop_layout({"keys": [None] * 15, "sliders": [], "infobars": []}, "/usr/bin/deck-vault", template, hotp="duo")
    key, gap, margin = 112, 22, 40
    width, height = margin * 2 + key * 5 + gap * 4, margin * 2 + key * 3 + gap * 2
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
             'role="img" aria-label="The Deck Vault profile on a 15-key Stream Deck">',
             "<title>The Deck Vault profile on a 15-key Stream Deck</title>",
             f'<rect width="{width}" height="{height}" rx="30" fill="#17181c"/>',
             f'<rect x="10" y="10" width="{width - 20}" height="{height - 20}" rx="22" fill="#0c0d10"/>']
    for index, button in enumerate(profile["keys"]):
        x, y = margin + (index % 5) * (key + gap), margin + (index // 5) * (key + gap)
        state = button["states"][0] if button else None
        parts.append(f'<rect x="{x}" y="{y}" width="{key}" height="{key}" rx="14" '
                     f'fill="{state["background_colour"] if state else "#1d1f25"}" stroke="#2b2e36" stroke-width="2"/>')
        if state:
            lines = state["text"].split("\n")
            for number, line in enumerate(lines):
                baseline = y + key / 2 + 10 + (number - (len(lines) - 1) / 2) * 32
                parts.append(f'<text x="{x + key / 2}" y="{baseline:.0f}" text-anchor="middle" fill="#ffffff" '
                             f'font-family="DejaVu Sans, Liberation Sans, Arial, sans-serif" font-size="27" '
                             f'font-weight="bold">{escape(line)}</text>')
    parts.append("</svg>")
    (DOCS / "stream-deck.svg").write_text("\n".join(parts) + "\n")


def gui():
    from deck_vault import gui as window_module
    from deck_vault.service import HostedAgent, rpc
    from PySide6.QtGui import QColor, QPalette
    application = window_module.create_application([])
    application.setStyle("Fusion")
    # The offscreen platform has no dark colour scheme of its own, so the palette is set
    # here, with the colours of KDE's Breeze Dark.
    palette = QPalette()
    roles = QPalette.ColorRole
    for role, colour in ((roles.Window, "#202326"), (roles.WindowText, "#fcfcfc"), (roles.Base, "#141618"),
                         (roles.AlternateBase, "#1d1f22"), (roles.Text, "#fcfcfc"), (roles.Button, "#292c30"),
                         (roles.ButtonText, "#fcfcfc"), (roles.BrightText, "#ffffff"), (roles.Highlight, "#3daee9"),
                         (roles.HighlightedText, "#fcfcfc"), (roles.PlaceholderText, "#8a8e93"),
                         (roles.ToolTipBase, "#292c30"), (roles.ToolTipText, "#fcfcfc"), (roles.Link, "#1d99f3"),
                         (roles.Light, "#40464c"), (roles.Midlight, "#33383d"), (roles.Mid, "#2a2e32"),
                         (roles.Dark, "#101113"), (roles.Shadow, "#000000")):
        palette.setColor(role, QColor(colour))
    for role in (roles.WindowText, roles.Text, roles.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#6e7175"))
    application.setPalette(palette)
    host = HostedAgent()
    if not host.start():
        raise SystemExit("Another Deck Vault agent is running in this environment.")
    try:
        rpc("init", password="made-up master password for the screenshot")
        for name, comment, enter in ENTRIES:
            rpc("put", name=name, secret="not a real password", enter=enter, comment=comment,
                typing_backend="serial" if "USB" in comment else "desktop")
        rpc("buttons-set", assignments={"1": "Laptop login", "2": "Email", "3": "Server console", "4": "Wi-Fi guest", "5": None})
        window = window_module.App()
        window.resize(380, 760)
        window.show()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            application.processEvents()
            time.sleep(0.01)
        assert window.state and not window.state["locked"] and window.table.rowCount() == len(ENTRIES)
        window.grab().save(str(DOCS / "gui.png"))
        (DOCS / "gui.png").chmod(0o644)  # The agent sets a private umask for this process.
        window.closed = True
        window.close()
    finally:
        host.close()


def main():
    DOCS.mkdir(exist_ok=True)
    stream_deck()
    with tempfile.TemporaryDirectory(prefix="deck-vault-images-") as scratch:
        runtime = Path(scratch, "run")
        runtime.mkdir(mode=0o700)
        os.environ.update(XDG_RUNTIME_DIR=str(runtime), DECK_VAULT_DATA_DIR=str(Path(scratch, "vault")),
                          QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="2")
        gui()
    print("Wrote", DOCS / "stream-deck.svg", "and", DOCS / "gui.png")


if __name__ == "__main__":
    main()
