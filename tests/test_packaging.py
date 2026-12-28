"""Release archives and installed command paths never rely on local user state."""
from pathlib import Path
import hashlib
import gzip
import runpy
import tarfile

import pytest

from deck_vault import cli, paths

# RPM tests import the installed package, with the source root absent from sys.path.
build_script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/build_rpm.py"))
metadata, write_source = build_script["metadata"], build_script["write_source"]
collect = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/collect_release.py"))["collect"]


@pytest.fixture
def source(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\nlicense = "MIT"\n')
    for name in ("README.md", "LICENSE", "deck-vault"):
        (tmp_path / name).write_text("test fixture\n")
    (tmp_path / "deck_vault").mkdir()
    (tmp_path / "deck_vault/__init__.py").write_text("")
    return tmp_path


def test_release_tag_must_match_version(source):
    assert metadata(source, "v1.2.3") == ("1.2.3", "MIT")
    with pytest.raises(ValueError, match="Tag must"):
        metadata(source, "v1.2.4")
    (source / "LICENSE").unlink()
    with pytest.raises(ValueError, match="LICENSE file"):
        metadata(source)


def test_source_archive_excludes_local_data_and_is_reproducible(source):
    for directory in (".venv", ".aws", ".git", "dist", "deck_vault/__pycache__"):
        (source / directory).mkdir(parents=True, exist_ok=True)
        (source / directory / "private.py").write_text("excluded")
    (source / "vault.json").write_text("excluded")
    (source / "deck_vault/vault.json").write_text("excluded")
    first, second = source / "first.tar.gz", source / "second.tar.gz"
    write_source(source, first, "1.2.3")
    write_source(source, second, "1.2.3")
    assert first.read_bytes() == second.read_bytes()
    with tarfile.open(first) as archive:
        assert set(archive.getnames()) == {
            f"deck-vault-1.2.3/{name}" for name in
            ("pyproject.toml", "README.md", "LICENSE", "deck-vault", "deck_vault/__init__.py")
        }


def test_source_archive_rejects_symlinks(source):
    (source / "deck_vault/linked.py").symlink_to(source / "LICENSE")
    with pytest.raises(ValueError, match="Not a regular source file"):
        write_source(source, source / "source.tar.gz", "1.2.3")


def test_launcher_in_checkout_and_installed_package(tmp_path, monkeypatch):
    module = tmp_path / "lib/site-packages/deck_vault/paths.py"
    module.parent.mkdir(parents=True)
    monkeypatch.setattr(paths, "__file__", str(module))
    interpreter = tmp_path / "bin/python3"
    interpreter.parent.mkdir()
    monkeypatch.setattr(paths.sys, "executable", str(interpreter))
    monkeypatch.setattr(paths.sysconfig, "get_path", lambda key: "/usr/bin")
    assert paths.launcher_path() == Path("/usr/bin/deck-vault")
    installed_launcher = interpreter.parent / "deck-vault"
    installed_launcher.write_text("installed launcher")
    monkeypatch.setattr(paths.sysconfig, "get_path", lambda key: "/usr/local/bin")
    assert paths.launcher_path() == installed_launcher
    checkout_launcher = module.parent.parent / "deck-vault"
    checkout_launcher.write_text("test launcher")
    assert paths.launcher_path() == checkout_launcher


def test_collects_platform_rpms_and_deduplicates_source(tmp_path):
    artifacts = tmp_path / "artifacts"
    for platform in ("fc45", "fc46"):
        directory = artifacts / platform
        directory.mkdir(parents=True)
        files = {f"deck-vault-1.2.3-1.{platform}.noarch.rpm": platform.encode(),
                 "deck-vault-1.2.3.tar.gz": b"identical source"}
        for name, data in files.items():
            (directory / name).write_bytes(data)
        (directory / "SHA256SUMS").write_text("".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items()))
    ubuntu, deb = artifacts / "ubuntu-26.04", "deck-vault_1.2.3-1+ubuntu26.04_all.deb"
    ubuntu.mkdir()
    (ubuntu / deb).write_bytes(b"ubuntu package")
    (ubuntu / "SHA256SUMS").write_text(f"{hashlib.sha256(b'ubuntu package').hexdigest()}  {deb}\n")
    output = tmp_path / "release"
    collect(artifacts, output)
    assert len(list(output.glob("*.rpm"))) == 2
    assert [path.name for path in output.glob("*.deb")] == [deb]
    assert len(list(output.glob("*.tar.gz"))) == 1
    assert len((output / "SHA256SUMS").read_text().splitlines()) == 4
    source = artifacts / "fc45/deck-vault-1.2.3.tar.gz"
    source.write_bytes(b"modified source")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        collect(artifacts, tmp_path / "broken")
    manifest = source.parent / "SHA256SUMS"
    manifest.write_text(manifest.read_text().replace(hashlib.sha256(b"identical source").hexdigest(),
                                                   hashlib.sha256(source.read_bytes()).hexdigest()))
    with pytest.raises(ValueError, match="Conflicting build assets"):
        collect(artifacts, tmp_path / "conflict")


def test_source_compression_can_differ_but_source_contents_cannot(tmp_path):
    artifacts = tmp_path / "artifacts"
    for index, level in enumerate((1, 9)):
        directory = artifacts / str(index)
        directory.mkdir(parents=True)
        data = gzip.compress(b"same source tar bytes" * 100, compresslevel=level, mtime=0)
        (directory / "source.tar.gz").write_bytes(data)
        (directory / "SHA256SUMS").write_text(f"{hashlib.sha256(data).hexdigest()}  source.tar.gz\n")
    collect(artifacts, tmp_path / "release")
    assert len(list((tmp_path / "release").glob("*.tar.gz"))) == 1
    data = gzip.compress(b"changed source tar bytes", mtime=0)
    (artifacts / "1/source.tar.gz").write_bytes(data)
    (artifacts / "1/SHA256SUMS").write_text(f"{hashlib.sha256(data).hexdigest()}  source.tar.gz\n")
    with pytest.raises(ValueError, match="Conflicting build assets"):
        collect(artifacts, tmp_path / "conflict")


def test_version_comes_from_the_checkout_or_the_installed_package(monkeypatch, tmp_path, capsys):
    version, _ = metadata(Path(__file__).resolve().parents[1], None)
    assert paths.version() == version
    with pytest.raises(SystemExit) as stop:
        cli.main(["--version"])
    assert stop.value.code == 0 and capsys.readouterr().out == f"deck-vault {version}\n"
    # An installed copy has no pyproject.toml of its own beside it and asks the package metadata.
    installed = tmp_path / "site-packages"
    (installed / "deck_vault").mkdir(parents=True)
    monkeypatch.setattr(paths, "__file__", str(installed / "deck_vault/paths.py"))
    monkeypatch.setattr(paths.metadata, "version", lambda name: {"deck-vault": "9.8.7"}[name])
    assert paths.version() == "9.8.7"
    (installed / "pyproject.toml").write_text('[project]\nname = "something-else"\nversion = "1.2.3"\n')
    assert paths.version() == "9.8.7"
    (installed / "pyproject.toml").write_text("not toml at all [")
    assert paths.version() == "9.8.7"

    def missing(name):
        raise paths.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(paths.metadata, "version", missing)
    assert paths.version() == "unknown"
