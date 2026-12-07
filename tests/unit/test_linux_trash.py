"""Linux recycling: the home Trash a desktop restores from, and every refusal that keeps a path in place."""
from __future__ import annotations

import os
from urllib.parse import unquote

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux Trash")


def _sdk():
    from talyx_sdk import recycle

    return recycle


def _trash(tmp_path, monkeypatch):
    data = tmp_path / "share"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    return data / "Trash"


def test_a_directory_moves_to_the_home_trash_with_a_record_a_desktop_can_read(tmp_path, monkeypatch):
    trash = _trash(tmp_path, monkeypatch)
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "notes.txt").write_text("keep me", encoding="utf-8")
    identity = folder.stat()
    _sdk().recycle_directory(folder, expected_identity=(identity.st_dev, identity.st_ino))

    infos = list((trash / "info").glob("*.trashinfo"))
    assert len(infos) == 1 and not folder.exists()
    recorded = infos[0].read_text(encoding="utf-8")
    assert recorded.startswith("[Trash Info]") and "DeletionDate=" in recorded
    assert unquote(recorded.split("Path=")[1].splitlines()[0]) == str(folder)
    assert (trash / "files" / infos[0].stem / "notes.txt").read_text(encoding="utf-8") == "keep me"
    for directory in (trash, trash / "info", trash / "files"):
        assert directory.stat().st_mode & 0o077 == 0, directory


def test_a_regular_file_is_recycled_too(tmp_path, monkeypatch):
    trash = _trash(tmp_path, monkeypatch)
    path = tmp_path / "temporary.py"
    path.write_text("print(1)", encoding="utf-8")
    _sdk().recycle_directory(path)
    assert not path.exists()
    entry = next((trash / "files").iterdir())
    assert entry.is_file() and entry.read_text(encoding="utf-8") == "print(1)"
    assert len(list((trash / "info").glob("*.trashinfo"))) == 1


def test_a_replaced_path_is_refused_and_left_in_place(tmp_path, monkeypatch):
    trash = _trash(tmp_path, monkeypatch)
    folder = tmp_path / "project"
    folder.mkdir()
    identity = folder.stat()
    folder.rename(tmp_path / "original")
    folder.mkdir()
    (folder / "replacement.txt").write_text("preserve me", encoding="utf-8")
    with pytest.raises(OSError, match="replaced"):
        _sdk().recycle_directory(folder, expected_identity=(identity.st_dev, identity.st_ino))
    assert (folder / "replacement.txt").read_text(encoding="utf-8") == "preserve me"
    assert (tmp_path / "original").is_dir()
    assert not list((trash / "info").glob("*.trashinfo"))


def test_an_unavailable_trash_refuses_without_deleting(tmp_path, monkeypatch):
    trash = _trash(tmp_path, monkeypatch)

    def unavailable(*_args):
        raise OSError("no atomic move")

    monkeypatch.setattr("talyx_sdk._linux_trash._rename_noreplace", unavailable)
    folder = tmp_path / "project"
    folder.mkdir()
    with pytest.raises(OSError, match="no atomic move"):
        _sdk().recycle_directory(folder)
    assert folder.is_dir()
    assert not list((trash / "info").glob("*.trashinfo"))


def test_a_symlink_is_refused_instead_of_dereferenced(tmp_path, monkeypatch):
    _trash(tmp_path, monkeypatch)
    target = tmp_path / "outside"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(OSError, match="regular file or a directory"):
        _sdk().recycle_directory(link)
    assert link.is_symlink() and target.is_dir()
