import tarfile

import pytest

from scripts import package_release


def test_bundle_uses_literal_version_from_validated_inputs(tmp_path, monkeypatch):
    # Source bundling also works when package initialization needs runtime dependencies.
    data = b'from unavailable_runtime import client\n__version__ = "1.0.dev2"\n'
    monkeypatch.setattr(
        package_release, "release_files", lambda: [("secondpass/__init__.py", data)]
    )
    bundle = package_release.build(tmp_path)
    assert bundle.name == "secondpass-1.0.dev2-source.tar.gz"
    with tarfile.open(bundle) as archive:
        member = archive.extractfile("secondpass-1.0.dev2/secondpass/__init__.py")
        assert member.read() == data


def test_bundle_rejects_invalid_version_before_creating_output(tmp_path, monkeypatch):
    data = b'__version__ = "bad/version"\n'
    monkeypatch.setattr(
        package_release, "release_files", lambda: [("secondpass/__init__.py", data)]
    )
    destination = tmp_path / "dist"
    with pytest.raises(ValueError, match="literal package version"):
        package_release.build(destination)
    assert not destination.exists()
