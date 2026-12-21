"""Regression tests for ``installer/frontend.mjs``: rebuilt entries are hashed, referenced and source-based."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
FRONTEND_SCRIPT = ROOT / "installer" / "frontend.mjs"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None or not (ROOT / "web" / "node_modules" / "vite").exists(),
    reason="Node.js and web/node_modules are required for the offline frontend build test",
)


def _run_build(web: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [NODE, "--max-old-space-size=2048", "frontend.mjs"],
        cwd=web,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def _make_workspace(tmp_path: Path, modules: dict[str, dict[str, str]]) -> Path:
    web = tmp_path / "web"
    (web / "src").mkdir(parents=True)
    (web / "index.html").write_text(
        '<!doctype html><html><body><div id="root"></div>'
        '<script type="module" src="/src/main.ts"></script></body></html>',
        encoding="utf-8",
    )
    (web / "src" / "main.ts").write_text('export const boot = "ok";\n', encoding="utf-8")
    os.symlink(ROOT / "web" / "node_modules", web / "node_modules", target_is_directory=True)
    shutil.copy2(FRONTEND_SCRIPT, web / "frontend.mjs")

    for module_id, files in modules.items():
        module_dir = tmp_path / "modules" / module_id
        (module_dir / "frontend").mkdir(parents=True)
        if "source_path" in files:
            source = module_dir / files["source_path"]
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(files["source_text"], encoding="utf-8")
        manifest = {
            "manifestVersion": 5,
            "id": module_id,
            "name": module_id.title(),
            "version": "1.0.0",
            "entries": {"frontend": files["manifest_frontend"]},
        }
        (module_dir / "talyx.module.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        if "installed_text" in files:
            (module_dir / "frontend" / "installed.js").write_text(files["installed_text"], encoding="utf-8")
    return web


def _installed_reference(installed: str) -> str:
    match = re.fullmatch(r'export \{ activate \} from "([^"]+)";\n', installed)
    assert match, installed
    return match.group(1)


def test_build_generates_hashed_entries_and_rewrites_stubs_from_source(tmp_path):
    web = _make_workspace(
        tmp_path,
        {
            "demo": {
                "manifest_frontend": "frontend/module.tsx",
                "source_path": "frontend/module.tsx",
                "source_text": 'export function activate(): string { return "from-source-v1"; }\n',
            },
            "legacy": {
                "manifest_frontend": "frontend/installed.js",
                "source_path": "frontend/module.ts",
                "source_text": 'export function activate(): string { return "from-legacy-source-v1"; }\n',
                "installed_text": 'export { activate } from "/entries/legacy.js?v=20261218b";\n',
            },
        },
    )

    first = _run_build(web)
    assert first.returncode == 0, first.stderr + first.stdout

    sources = {
        "demo": "from-source-v1",
        "legacy": "from-legacy-source-v1",
    }
    references = {}
    for module_id, marker in sources.items():
        manifest = json.loads((tmp_path / "modules" / module_id / "talyx.module.json").read_text(encoding="utf-8"))
        assert manifest["entries"]["frontend"] == "frontend/installed.js"
        installed = (tmp_path / "modules" / module_id / "frontend" / "installed.js").read_text(encoding="utf-8")
        reference = _installed_reference(installed)
        assert "?" not in reference
        assert re.fullmatch(rf"/entries/{module_id}-[A-Za-z0-9_-]{{8,}}\.js", reference)
        entry_file = web / "dist" / reference.removeprefix("/")
        assert entry_file.is_file(), reference
        assert marker in entry_file.read_text(encoding="utf-8")
        assert not (web / "dist" / "entries" / f"{module_id}.js").exists()
        references[module_id] = reference

    # Re-running against the rewritten installed manifests must not build the old stub as an entry.
    second = _run_build(web)
    assert second.returncode == 0, second.stderr + second.stdout
    for module_id, reference in references.items():
        manifest = json.loads((tmp_path / "modules" / module_id / "talyx.module.json").read_text(encoding="utf-8"))
        assert manifest["entries"]["frontend"] == "frontend/installed.js"
        installed = (tmp_path / "modules" / module_id / "frontend" / "installed.js").read_text(encoding="utf-8")
        assert _installed_reference(installed) == reference
        assert (web / "dist" / reference.removeprefix("/")).is_file()


def test_build_refuses_installed_stub_without_a_source_entry(tmp_path):
    web = _make_workspace(
        tmp_path,
        {
            "backendonly": {
                "manifest_frontend": "frontend/installed.js",
                "installed_text": 'export { activate } from "/entries/backendonly.js?v=20261218b";\n',
            },
        },
    )
    result = _run_build(web)
    assert result.returncode != 0
    output = result.stderr + result.stdout
    assert "Missing frontend source entry for module backendonly" in output
