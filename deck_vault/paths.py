"""Find the launcher and the version in a source checkout or a normal Python installation."""
from importlib import metadata
from pathlib import Path
import sys
import sysconfig
import tomllib


def version():
    """The version of the code that is running.

    A source checkout is described by its own pyproject.toml, whatever copy may also
    be installed; an installed package by its metadata.
    """
    try:
        project = tomllib.loads((Path(__file__).resolve().parent.parent / "pyproject.toml").read_text())["project"]
        if project["name"] == "deck-vault":
            return str(project["version"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        return metadata.version("deck-vault")
    except metadata.PackageNotFoundError:
        return "unknown"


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
