"""Unit tests for Quant host Python environment detection across POSIX symlinks and Windows layouts."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from modules.quant.backend.packages import host_environment_info


def test_host_environment_info_preserves_venv_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_py = tmp_path / "uv-python" / "cpython-3.13" / "bin" / "python3.13"
    base_py.parent.mkdir(parents=True)
    base_py.write_text("", encoding="utf-8")

    venv_dir = tmp_path / "project" / ".venv"
    venv_py = venv_dir / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    try:
        venv_py.symlink_to(base_py)
    except OSError as exc:
        pytest.skip(f"symlinks unsupported in this environment: {exc}")

    monkeypatch.setattr(sys, "executable", str(venv_py))
    info = host_environment_info()

    assert info["mode"] == "host"
    assert info["preparationId"] is None
    assert info["interpreterPath"] == str(venv_py)
    assert info["environmentPath"] == str(venv_dir)
    assert Path(info["interpreterPath"]).is_symlink()
    assert Path(info["interpreterPath"]).resolve() == base_py.resolve()

    # Relative / unnormalized segments still collapse without dereferencing the venv symlink.
    unnormalized = os.path.join(str(venv_dir), "bin", "..", "bin", "python")
    monkeypatch.setattr(sys, "executable", unnormalized)
    normalized_info = host_environment_info()
    assert normalized_info["interpreterPath"] == str(venv_py)
    assert normalized_info["environmentPath"] == str(venv_dir)


def test_host_environment_info_supports_windows_scripts_and_flat_layouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    win_venv = tmp_path / "win-project" / ".venv"
    win_py = win_venv / "Scripts" / "python.exe"
    win_py.parent.mkdir(parents=True)
    win_py.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "executable", str(win_py))
    win_info = host_environment_info()
    assert win_info["interpreterPath"] == str(win_py)
    assert win_info["environmentPath"] == str(win_venv)

    flat_dir = tmp_path / "embedded-python"
    flat_py = flat_dir / "python.exe"
    flat_dir.mkdir(parents=True)
    flat_py.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "executable", str(flat_py))
    flat_info = host_environment_info()
    assert flat_info["interpreterPath"] == str(flat_py)
    assert flat_info["environmentPath"] == str(flat_dir)


def test_host_environment_info_matches_active_host_executable():
    info = host_environment_info()
    expected = Path(os.path.abspath(sys.executable))
    assert info["interpreterPath"] == str(expected)
    expected_root = expected.parent.parent if expected.parent.name.casefold() in {"scripts", "bin"} else expected.parent
    assert info["environmentPath"] == str(expected_root)
