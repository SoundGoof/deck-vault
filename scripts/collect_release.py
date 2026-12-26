#!/usr/bin/env python3
"""Verify each package build's checksums and combine its release assets."""
import argparse
import gzip
import hashlib
from pathlib import Path
import re
import shutil


def collect(artifacts, output):
    packages = sorted(path for path in artifacts.iterdir() if path.is_dir())
    if not packages:
        raise ValueError("No build artifacts found.")
    files = {}
    for package in packages:
        manifest = (package / "SHA256SUMS").read_text().splitlines()
        if not manifest:
            raise ValueError(f"Empty checksum manifest: {package.name}")
        for line in manifest:
            match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.+-]+)", line)
            if not match:
                raise ValueError(f"Invalid checksum entry in {package.name}")
            digest, name = match.groups()
            path = package / name
            if not name.endswith((".rpm", ".deb", ".tar.gz")) or path.is_symlink() or not path.is_file():
                raise ValueError(f"Invalid release asset: {name}")
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Checksum mismatch: {package.name}/{name}")
            if name in files and files[name][0] != digest:
                # Python/zlib versions can encode identical tar bytes differently.
                # Verify each compressed checksum first, then compare the full tar.
                identical_source = False
                if name.endswith(".tar.gz"):
                    try:
                        identical_source = gzip.decompress(path.read_bytes()) == gzip.decompress(files[name][1].read_bytes())
                    except (OSError, EOFError):
                        pass
                if not identical_source:
                    raise ValueError(f"Conflicting build assets: {name}")
                continue
            files[name] = digest, path
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Release output directory must be empty.")
    for name, (_, path) in sorted(files.items()):
        shutil.copyfile(path, output / name)
    (output / "SHA256SUMS").write_text("".join(
        f"{digest}  {name}\n" for name, (digest, _) in sorted(files.items())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    collect(args.artifacts, args.output)
