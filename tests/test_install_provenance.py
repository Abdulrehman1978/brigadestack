"""Installed build metadata used by verification evidence."""

from importlib import metadata

import pytest

from brigade import __version__, install_provenance


@pytest.fixture
def dist_info(tmp_path, monkeypatch):
    path = tmp_path / "brigadestack-1.2.3.dist-info"
    path.mkdir()
    (path / "METADATA").write_text("Metadata-Version: 2.1\nName: brigadestack\nVersion: 1.2.3\n", encoding="utf-8")

    def distribution(name):
        assert name == "brigadestack"
        return metadata.PathDistribution(path)

    monkeypatch.setattr(metadata, "distribution", distribution)
    monkeypatch.setattr(install_provenance, "_provenance", None)
    return path


@pytest.mark.parametrize(
    ("direct_url", "source", "commit"),
    [
        ('{"vcs_info": {"commit_id": "' + "a" * 40 + '"}}', "vcs", "a" * 40),
        ('{"vcs_info": {"commit_id": "' + "b" * 64 + '"}}', "vcs", "b" * 64),
        ('{"dir_info": {"editable": true}}', "editable", None),
        (None, "index", None),
        ('{"archive_info": {}}', "archive", None),
        ("{", "unknown", None),
        ("[]", "unknown", None),
        ('{"archive_info": false}', "unknown", None),
        ('{"dir_info": {"editable": 1}}', "unknown", None),
        ('{"vcs_info": {"commit_id": "' + "g" * 40 + '"}}', "unknown", None),
        ('{"vcs_info": {"commit_id": "' + "A" * 40 + '"}}', "unknown", None),
        ('{"vcs_info": {"commit_id": "abc"}}', "unknown", None),
    ],
)
def test_classifies_install_metadata(dist_info, direct_url, source, commit):
    if direct_url is not None:
        (dist_info / "direct_url.json").write_text(direct_url, encoding="utf-8")

    assert install_provenance.installed_build() == {"version": "1.2.3", "source": source, "source_commit": commit}


def test_missing_distribution_falls_back_to_package_version(dist_info, monkeypatch):
    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "distribution", missing)

    assert install_provenance.installed_build() == {"version": __version__, "source": "unknown", "source_commit": None}


def test_unreadable_direct_url_keeps_metadata_version(dist_info):
    (dist_info / "direct_url.json").write_bytes(b"\xff")

    assert install_provenance.installed_build() == {"version": "1.2.3", "source": "unknown", "source_commit": None}


def test_repeated_calls_do_not_read_metadata_again(dist_info):
    path = dist_info / "direct_url.json"
    path.write_text('{"archive_info": {}}', encoding="utf-8")
    expected = {"version": "1.2.3", "source": "archive", "source_commit": None}

    assert install_provenance.installed_build() == expected
    path.unlink()
    assert install_provenance.installed_build() == expected
