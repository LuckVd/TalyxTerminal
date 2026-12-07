"""The research runtime's locks carry every platform's wheel: a rebuild on one host never drops the other."""
from __future__ import annotations

import tempfile
from pathlib import Path

from scripts.build_research_runtime import (
    lock_entries,
    qlib_pins,
    split_platform_locks,
    wheel_platform,
)


def test_a_wheel_names_its_platform_marker():
    assert wheel_platform("pyqlib-0.9.8-1talyx-cp312-cp312-win_amd64.whl") == "win32"
    assert wheel_platform("pyqlib-0.9.8-cp312-cp312-linux_x86_64.whl") == "linux"


def test_rebuilding_one_platform_keeps_the_other_platforms_wheel():
    pins = (
        "numpy==2.4.6\n"
        "pyqlib @ file:./wheels/pyqlib-0.9.8-1talyx-cp312-cp312-win_amd64.whl ; sys_platform == 'win32'\n"
        "pyqlib @ file:./wheels/pyqlib-0.9.8-cp312-cp312-linux_x86_64.whl ; sys_platform == 'linux'\n"
    )
    result = qlib_pins("numpy==2.4.6\n", pins, {}, "linux", Path("wheels/pyqlib-0.9.9-cp312-cp312-linux_x86_64.whl"))
    assert "win_amd64" in result and "linux_x86_64" in result
    assert result.count("pyqlib @") == 2 and result.index("win_amd64") < result.index("linux_x86_64")


def test_a_legacy_pins_file_still_carries_the_other_platform_from_the_identity():
    recorded = {"qlib": {"path": "wheels/pyqlib-0.9.8-1talyx-cp312-cp312-win_amd64.whl", "sha256": "x"}}
    result = qlib_pins("numpy==2.4.6\n", "", recorded, "linux", Path("wheels/pyqlib-0.9.8-cp312-cp312-linux_x86_64.whl"))
    assert "win_amd64" in result and "linux_x86_64" in result


def test_compiling_each_platform_and_merging_keeps_both_entries():
    windows = "numpy==2.4.6 \\\n    --hash=sha256:aaa\npyqlib @ file:./w.whl ; sys_platform == 'win32' \\\n    --hash=sha256:bbb\n"
    linux = "numpy==2.4.6 \\\n    --hash=sha256:aaa\npyqlib @ file:./l.whl ; sys_platform == 'linux' \\\n    --hash=sha256:ccc\n"
    with tempfile.TemporaryDirectory() as scratch:
        first, second = Path(scratch) / "windows.lock", Path(scratch) / "linux.lock"
        first.write_text(windows, encoding="utf-8")
        second.write_text(linux, encoding="utf-8")
        merged = split_platform_locks({"windows": first, "linux": second})
    entries = lock_entries(merged)
    assert set(entries) == {"numpy==2.4.6",
                            "pyqlib @ file:./w.whl ; sys_platform == 'win32'",
                            "pyqlib @ file:./l.whl ; sys_platform == 'linux'"}
    assert all(any(line.strip().startswith("--hash=") for line in block) for block in entries.values())


def test_an_entry_only_one_platform_resolved_gets_that_platforms_marker():
    windows = "numpy==2.4.6 \\\n    --hash=sha256:aaa\npywin32==312 \\\n    --hash=sha256:bbb\npyqlib @ file:./w.whl ; sys_platform == 'win32' \\\n    --hash=sha256:ccc\n"
    linux = "numpy==2.4.6 \\\n    --hash=sha256:aaa\npyqlib @ file:./l.whl ; sys_platform == 'linux' \\\n    --hash=sha256:ddd\n"
    with tempfile.TemporaryDirectory() as scratch:
        first, second = Path(scratch) / "windows.lock", Path(scratch) / "linux.lock"
        first.write_text(windows, encoding="utf-8")
        second.write_text(linux, encoding="utf-8")
        merged = split_platform_locks({"windows": first, "linux": second})
    assert "pywin32==312 ; sys_platform == 'win32'" in merged
    assert "pyqlib @ file:./w.whl ; sys_platform == 'win32'" in merged
    assert "pyqlib @ file:./l.whl ; sys_platform == 'linux'" in merged
    assert "numpy==2.4.6 ;" not in merged
