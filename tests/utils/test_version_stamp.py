"""hive.version names the commit an AIDEV publish stamps into the image, else the one _version.py records."""

# private-test-exempt: checks hive.version's fallback to the build-generated hive/_version.py, which has no public API to read it from

import importlib
from collections.abc import Iterator
from datetime import datetime

import pytest

import hive._version as generated
import hive.version


@pytest.fixture
def reload_version(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv('HIVEMIND_GIT_REVISION', raising=False)
    monkeypatch.delenv('HIVEMIND_GIT_DATE', raising=False)
    yield
    monkeypatch.undo()
    importlib.reload(hive.version)


def test_unstamped_reads_generated_version(reload_version: None) -> None:
    version = importlib.reload(hive.version)

    assert version.GIT_REVISION == generated.__git_revision__
    assert version.GIT_DATE == datetime.fromisoformat(generated.__git_revision_date__)
    assert version.VERSION == generated.__version__


def test_stamped_commit_overrides_generated_one(reload_version: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('HIVEMIND_GIT_REVISION', '1966dbb968e12c1fb2012e3a57a634ce06cfed6b')
    monkeypatch.setenv('HIVEMIND_GIT_DATE', '2026-12-04T21:04:06+02:00')

    version = importlib.reload(hive.version)

    assert version.GIT_REVISION == '1966dbb968e12c1fb2012e3a57a634ce06cfed6b'
    # Naive UTC, as _version.py writes it, so hive_state's TIMESTAMP holds the same instant.
    assert version.GIT_DATE == datetime(2026, 12, 4, 19, 4, 6)
    assert version.VERSION == generated.__version__


def test_empty_stamp_falls_back_to_generated_version(reload_version: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('HIVEMIND_GIT_REVISION', '')
    monkeypatch.setenv('HIVEMIND_GIT_DATE', '')

    version = importlib.reload(hive.version)

    assert version.GIT_REVISION == generated.__git_revision__
    assert version.GIT_DATE == datetime.fromisoformat(generated.__git_revision_date__)
