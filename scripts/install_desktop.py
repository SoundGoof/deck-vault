#!/usr/bin/python3
"""Install launchers and give every Stream Deck its own Deck Vault profile.

Each deck that OpenDeck knows gets a profile holding the vault buttons, selected by
default, so a deck at home and a deck at work behave the same. No other profile is
touched, and decks already set up are left alone. With --hotp, the profile also
gets a button that types an HOTP token.
"""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from deck_vault.opendeck import install, VAULT_PROFILE
from deck_vault.storage import VaultError, atomic_write


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", metavar="SERIAL", help="Only this Stream Deck (default: every deck OpenDeck knows)")
    parser.add_argument("--hotp", metavar="NAME", nargs="?", const="duo",
                        help="Also add a button typing this HOTP token (default name: duo)")
    parser.add_argument("--profile", metavar="NAME", default=VAULT_PROFILE,
                        help=f"Name of the profile for the vault buttons (default: {VAULT_PROFILE})")
    args = parser.parse_args()
    launcher = ROOT / "deck-vault"
    try:
        outcomes = install(Path.home() / ".config/opendeck/profiles", launcher, args.device, args.profile, args.hotp)
    except VaultError as error:
        raise SystemExit(str(error))
    for serial, (state, detail) in outcomes.items():
        print(f"Stream Deck {serial}: {state}. {detail}")
    if not any(state in ("installed", "current") for state, _ in outcomes.values()):
        raise SystemExit("No Stream Deck has the Deck Vault buttons. Launchers were not installed.")
    bindir = Path.home() / ".local/bin"
    bindir.mkdir(parents=True, exist_ok=True)
    link = bindir / "deck-vault"
    if link.exists() or link.is_symlink():
        if link.resolve() != launcher:
            raise SystemExit(f"Existing {link} belongs to something else; launcher not replaced.")
    else:
        link.symlink_to(launcher)
    applications = Path.home() / ".local/share/applications"
    applications.mkdir(parents=True, exist_ok=True)
    entry = applications / "local.deck-vault.desktop"
    executable = str(launcher).replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    atomic_write(entry, ("[Desktop Entry]\nType=Application\nName=Deck Vault\n"
                         "Comment=Encrypted passwords for your Stream Deck\n"
                         f'Exec="{executable}" gui\nIcon=dialog-password\n'
                         "Terminal=false\nCategories=Utility;Security;\n").encode())
    print(f"Installed {link} and application-menu launcher.")


if __name__ == "__main__":
    main()
