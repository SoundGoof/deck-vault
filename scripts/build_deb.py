#!/usr/bin/env python3
"""Build the Ubuntu package from the same source allowlist as the RPM; never package user data."""
import argparse
from email.utils import formatdate
import hashlib
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent.parent
source_tools = runpy.run_path(str(ROOT / "scripts/build_rpm.py"))
metadata, write_source = source_tools["metadata"], source_tools["write_source"]


def release():
    """This system's id, version and codename, e.g. ("ubuntu", "26.04", "resolute")."""
    fields = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line)
    return tuple(fields.get(name, "").strip('"') for name in ("ID", "VERSION_ID", "VERSION_CODENAME"))


def changelog(version, revision, codename, maintainer):
    return (f"deck-vault ({version}-{revision}) {codename}; urgency=medium\n\n"
            f"  * Release {version}.\n\n"
            f" -- {maintainer}  {formatdate(int(os.environ.get('SOURCE_DATE_EPOCH', 0)) or None)}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Require this tag to match the project version")
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    try:
        version, _ = metadata(ROOT, args.tag)
    except ValueError as error:
        parser.error(str(error))
    system, system_version, codename = release()
    if not system or not system_version or not codename:
        parser.error("Cannot tell which distribution release this is from /etc/os-release.")
    control = (ROOT / "packaging/debian/control").read_text()
    maintainer = next(line.split(":", 1)[1].strip() for line in control.splitlines() if line.startswith("Maintainer:"))
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="deck-vault-deb-") as temporary:
        top = Path(temporary)
        archive = top / f"deck-vault-{version}.tar.gz"
        write_source(ROOT, archive, version)
        with tarfile.open(archive) as source:
            source.extractall(top, filter="data")
        tree = top / f"deck-vault-{version}"
        shutil.copytree(ROOT / "packaging/debian", tree / "debian")
        # The revision names the release the package was built and tested on.
        (tree / "debian/changelog").write_text(changelog(version, f"1+{system}{system_version}", codename, maintainer))
        (tree / "debian/rules").chmod(0o755)
        # dpkg insists on a C toolchain (build-essential) for every build. This package is
        # pure Python, so that check is skipped; a missing real dependency fails the tests.
        subprocess.run(["dpkg-buildpackage", "--no-sign", "--build=binary", "--no-check-builddeps"], cwd=tree, check=True)
        packages = sorted(top.glob("*.deb"))
        if len(packages) != 1:
            raise RuntimeError("Expected exactly one binary package.")
        checksums = []
        for asset in packages:
            shutil.copy2(asset, output / asset.name)
            checksums.append(f"{hashlib.sha256(asset.read_bytes()).hexdigest()}  {asset.name}\n")
        (output / "SHA256SUMS").write_text("".join(checksums))
    print(f"Release assets written to {output}")


if __name__ == "__main__":
    main()
