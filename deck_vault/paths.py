"""Find the launcher in a source checkout or a normal Python installation."""
from pathlib import Path
import sys
import sysconfig


def launcher_path():
    checkout = Path(__file__).resolve().parent.parent / "deck-vault"
    if checkout.is_file():
        return checkout
    # Fedora's sysconfig defaults to /usr/local/bin even for /usr/bin/python3.
    # RPM and virtualenv entry points live beside their Python interpreter.
    installed = Path(sys.executable).parent / "deck-vault"
    if installed.is_file():
        return installed
    return Path(sysconfig.get_path("scripts")) / "deck-vault"
