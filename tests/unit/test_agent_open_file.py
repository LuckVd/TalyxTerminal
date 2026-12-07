"""Opening an attachment outside Windows uses the desktop's file manager, never explorer.exe."""
from __future__ import annotations

import asyncio
import os
import sqlite3
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux file manager fallback")

from modules.agent.backend import files as files_module
from modules.agent.backend.files import Files


class Store:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.transaction = lambda: SimpleNamespace(__enter__=lambda self: self, __exit__=lambda *items: False)


class Service:
    def __init__(self, root):
        self.root = root
        self.store = Store()
        self.ctx = SimpleNamespace(extensions=self.extensions)

    async def extensions(self, name):
        return []

    def attachment(self, identity, conversation):
        return {"mime": "text/plain"}


def test_a_missing_file_manager_is_reported_and_no_windows_shell_is_started(tmp_path, monkeypatch):
    (tmp_path / "attachments").mkdir()
    (tmp_path / "attachments" / "a1").write_text("hello", encoding="utf-8")
    opened = []

    def unavailable(path):
        opened.append(path)
        raise RuntimeError("No file manager was found")

    monkeypatch.setattr(files_module, "open_folder", unavailable)
    service = Service(tmp_path)
    with pytest.raises(RuntimeError, match="No file manager"):
        asyncio.run(Files(service).open("ws", "/attachments/a1", "conversation"))
    assert opened and str(tmp_path) in opened[0]
