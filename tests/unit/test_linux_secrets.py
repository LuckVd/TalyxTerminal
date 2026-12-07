"""The Linux secret file: private, atomic, and never leaving memory and disk disagreeing."""
from __future__ import annotations

import os

import pytest

from host.secrets import FileSecrets

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux secret file")


def test_a_key_survives_a_new_instance_and_the_file_is_private(tmp_path):
    path = tmp_path / "platform" / "secrets.json"
    FileSecrets(path).write("TALYX/x/m/key", "value")
    assert FileSecrets(path).read("TALYX/x/m/key") == "value"
    assert path.stat().st_mode & 0o077 == 0
    assert path.with_name(path.name + ".lock").stat().st_mode & 0o077 == 0
    FileSecrets(path).write("TALYX/x/m/key", None)
    assert FileSecrets(path).read("TALYX/x/m/key") is None


def test_two_instances_on_one_root_do_not_lose_each_other_s_keys(tmp_path):
    path = tmp_path / "secrets.json"
    first, second = FileSecrets(path), FileSecrets(path)
    first.write("a", "1")
    second.write("b", "2")
    assert first.read("a") == "1" and first.read("b") == "2"


def test_a_failed_save_leaves_the_previous_value_on_disk_and_in_the_next_read(tmp_path, monkeypatch):
    path = tmp_path / "secrets.json"
    FileSecrets(path).write("key", "old")

    def failing(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing)
    with pytest.raises(OSError, match="disk full"):
        FileSecrets(path).write("key", "new")
    assert FileSecrets(path).read("key") == "old"
    assert not list(tmp_path.glob("*.tmp"))
