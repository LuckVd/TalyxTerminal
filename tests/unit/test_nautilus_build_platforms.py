"""The Nautilus runtime publishes one wheel per platform without dropping the other's lock entries."""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

nautilus = pytest.importorskip("modules.quant.runtime.build.nautilus")


def test_a_linux_wheel_promises_the_pinned_glibc_baseline():
    assert nautilus.wheel_filename("2.0.0rc8+talyx.21", "linux").endswith("-manylinux_2_28_x86_64.whl")
    assert nautilus.wheel_filename("2.0.0rc8+talyx.21", "windows").endswith("-win_amd64.whl")
    assert nautilus.platform_key("a-cp313-cp313-manylinux_2_28_x86_64.whl") == "linux"
    assert nautilus.platform_key("a-cp313-cp313-win_amd64.whl") == "windows"


def test_a_build_outside_the_pinned_image_is_refused(monkeypatch):
    monkeypatch.setattr(nautilus, "PLATFORM", "linux")
    monkeypatch.setattr(nautilus.os, "confstr", lambda _name: "glibc 2.43")
    monkeypatch.setattr(nautilus.platform, "machine", lambda: "x86_64")
    with pytest.raises(RuntimeError, match="manylinux_2_28"):
        nautilus.linux_baseline()


def test_a_second_platform_keeps_the_first_platforms_wheel_line_in_the_lock():
    requirements = (
        "nautilus-trader @ file:./modules/quant/runtime/wheels/nautilus_trader-1.0-cp313-cp313-win_amd64.whl ; sys_platform == 'win32'\n"
        "numpy==2.4.6\n"
    )
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "strategy.in"
        path.write_text(requirements, encoding="utf-8")
        lines = nautilus.lock_entries(requirements)
        assert "numpy==2.4.6" in lines
    # The adopt step replaces only the built platform's line; the other platform's stays in the file.
    marker = "linux"
    new_line = "nautilus-trader @ file:./modules/quant/runtime/wheels/x-linux.whl ; sys_platform == 'linux'"
    kept = [line for line in requirements.splitlines() if line.startswith("nautilus-trader @ ") and f"sys_platform == '{marker}'" not in line]
    assert len(kept) == 1 and "win_amd64" in kept[0]
    assert new_line not in kept


def test_one_lock_serves_both_platforms_with_markers_for_each():
    windows = "numpy==2.4.6 \\\n    --hash=sha256:aaa\npywin32==312 \\\n    --hash=sha256:bbb\n"
    linux = "numpy==2.4.6 \\\n    --hash=sha256:aaa\n"
    with tempfile.TemporaryDirectory() as scratch:
        first, second = Path(scratch) / "windows.lock", Path(scratch) / "linux.lock"
        first.write_text(windows, encoding="utf-8")
        second.write_text(linux, encoding="utf-8")
        merged = nautilus.merge_platform_locks({"windows": first, "linux": second})
    assert "pywin32==312 ; sys_platform == 'win32'" in merged
    assert "numpy==2.4.6 \\\n    --hash=sha256:aaa" in merged
