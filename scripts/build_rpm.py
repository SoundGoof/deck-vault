#!/usr/bin/env python3
"""Build release assets from an explicit source allowlist; never package user data."""
import argparse
import gzip
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parent.parent


def metadata(root, tag=None):
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    version = project["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Release version must be MAJOR.MINOR.PATCH.")
    if tag is not None and tag != f"v{version}":
        raise ValueError(f"Tag must be v{version}, matching pyproject.toml.")
    license_id = project.get("license")
    if not isinstance(license_id, str) or not re.fullmatch(r"[A-Za-z0-9.+-]+", license_id):
        raise ValueError("Choose an SPDX license identifier in project.license before building.")
    if not (root / "LICENSE").is_file():
        raise ValueError("A LICENSE file is required before building.")
    return version, license_id


def source_files(root):
    files = [root / name for name in ("pyproject.toml", "README.md", "LICENSE", "deck-vault")]
    for directory, pattern in (("deck_vault", "*.py"), ("tests", "*.py"),
                               ("scripts", "*.py"), ("packaging", "*.spec.in"),
                               ("packaging", "*.desktop"), (".github/workflows", "*.yml"),
                               *(("packaging/debian", name) for name in (
                                   "control", "copyright", "rules", "py3dist-overrides", "deck-vault.*")),
                               ("packaging/debian/source", "format")):
        files.extend(sorted((root / directory).glob(pattern)))
    for path in files:
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Not a regular source file: {path.relative_to(root)}")
    return files


def write_source(root, destination, version):
    # Stable ordering, ownership and timestamps make the archive reproducible.
    with destination.open("wb") as output, gzip.GzipFile(fileobj=output, mode="wb", filename="", mtime=0, compresslevel=9) as zipped:
        with tarfile.open(fileobj=zipped, mode="w") as archive:
            for path in source_files(root):
                info = archive.gettarinfo(str(path), arcname=f"deck-vault-{version}/{path.relative_to(root)}")
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ""
                info.mode = 0o755 if path.name == "deck-vault" else 0o644
                with path.open("rb") as source:
                    archive.addfile(info, source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Require this tag to match the project version")
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--source-only", action="store_true", help="Create source archive without running rpmbuild")
    args = parser.parse_args()
    try:
        version, license_id = metadata(ROOT, args.tag)
    except ValueError as error:
        parser.error(str(error))
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="deck-vault-rpm-") as temporary:
        top = Path(temporary)
        for directory in ("SOURCES", "SPECS", "BUILD", "BUILDROOT", "RPMS", "SRPMS"):
            (top / directory).mkdir()
        source = top / "SOURCES" / f"deck-vault-{version}.tar.gz"
        write_source(ROOT, source, version)
        assets = [source]
        if not args.source_only:
            spec = top / "SPECS/deck-vault.spec"
            template = (ROOT / "packaging/deck-vault.spec.in").read_text()
            spec.write_text(template.replace("@VERSION@", version).replace("@LICENSE@", license_id))
            subprocess.run(["rpmbuild", "-ba", "--define", f"_topdir {top}", str(spec)], check=True)
            assets.extend(sorted((top / "RPMS").rglob("*.rpm")))
            assets.extend(sorted((top / "SRPMS").glob("*.rpm")))
            if len(assets) != 3:
                raise RuntimeError("Expected one binary RPM and one source RPM.")
        checksums = []
        for asset in assets:
            shutil.copy2(asset, output / asset.name)
            checksums.append(f"{hashlib.sha256(asset.read_bytes()).hexdigest()}  {asset.name}\n")
        (output / "SHA256SUMS").write_text("".join(checksums))
    print(f"Release assets written to {output}")


if __name__ == "__main__":
    main()
