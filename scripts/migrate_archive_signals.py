#!/usr/bin/env python
"""Migrate archived Quant v0.3 core A-share stock-selection factors into Quant v0.3.5 signals.

Reads ``user/module-files/quant/archive-v0.3/`` strictly read-only, derives the three core signals
(中证500低波动(月), 中证500反转(月), 沪深300股息率(月)), validates them with the v0.3.5 Signal adapter and
either reports the plan (``--dry-run``) or creates/updates them through the same Quant object-store
actions used by ``quant.create_object`` / ``quant.update_object`` (idempotent: a second run with the
same archive leaves every object unchanged).

Usage:
    python scripts/migrate_archive_signals.py --dry-run
    python scripts/migrate_archive_signals.py [--quant-data-dir DIR] [--workspace-id ID] [--json]
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_ARCHIVE = ROOT / "user" / "module-files" / "quant" / "archive-v0.3"
DEFAULT_QUANT_DATA = ROOT / "data" / "store" / "modules" / "quant"
DEFAULT_WORKSPACE = "8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0"

# Target library item names in the archived library (the v3 沪深300股息率(月) supersedes v2).
TARGET_ITEMS: tuple[tuple[str, str], ...] = (
    ("lowvol", "中证500低波动(月)"),
    ("reversal", "中证500反转(月)"),
    ("dividend_yield", "沪深300股息率(月)"),
)

DIVIDEND_YIELD_SIGNAL_CODE = '''"""Dividend yield: trailing 12-month cash dividends over month-end price.

Adapted for Quant v0.3.5 Signal ``code`` mode from the archived factor 因子6 沪深300股息率(月) v3:
cash dividends now come from the frozen ``corporate_actions`` extra through ``data.corporate_actions``
instead of reading Market's local action files directly; no filesystem or network access is performed.
"""
import pandas as pd


def compute(data):
    closes = data.close
    if closes is None or closes.empty:
        raise ValueError("Dividend yield signal needs close prices.")
    actions = getattr(data, "corporate_actions", {}) or {}
    symbols = [str(column) for column in closes.columns]
    rows = []
    for symbol in symbols:
        for event in actions.get(symbol, []) or []:
            if not isinstance(event, dict) or event.get("factorOnly"):
                continue
            amount = event.get("cashDividend")
            if amount is None:
                amount = event.get("amount")
            if amount is None:
                continue
            try:
                value = float(amount)
            except (TypeError, ValueError):
                continue
            ex_date = event.get("exDate")
            if not ex_date or value <= 0:
                continue
            rows.append({"exDate": ex_date, "amount": value, "symbol": symbol})
    if not rows:
        raise RuntimeError("No cash dividend actions found for this universe/window.")
    cash = pd.DataFrame(rows, columns=["exDate", "amount", "symbol"])
    ex_dates = pd.to_datetime(cash["exDate"])
    if closes.index.tz is not None:
        ex_dates = ex_dates.dt.tz_localize(closes.index.tz) if ex_dates.dt.tz is None else ex_dates.dt.tz_convert(closes.index.tz)
    elif ex_dates.dt.tz is not None:
        ex_dates = ex_dates.dt.tz_localize(None)
    cash["exDate"] = ex_dates
    cash["amount"] = pd.to_numeric(cash["amount"], errors="coerce")
    cash = cash.dropna(subset=["amount"])
    if cash.empty:
        return pd.DataFrame(float("nan"), index=closes.index, columns=closes.columns)
    last_date = closes.index.max()
    cash = cash[cash["exDate"] <= last_date]
    if cash.empty:
        # This action regime has no dividend yet; rows before the first dividend stay unscored.
        return pd.DataFrame(float("nan"), index=closes.index, columns=closes.columns)
    monthly = closes.resample("ME").last()
    ex_period = cash["exDate"].dt.tz_localize(None) if cash["exDate"].dt.tz is not None else cash["exDate"]
    dividends = cash.assign(month=ex_period.dt.to_period("M")).pivot_table(
        index="month",
        columns="symbol",
        values="amount",
        aggfunc="sum",
    )
    ttm = dividends.rolling(12, min_periods=1).sum()
    ttm.index = ttm.index.to_timestamp("M")
    if monthly.index.tz is not None:
        ttm.index = ttm.index.tz_localize(monthly.index.tz)
    aligned = ttm.reindex(monthly.index).ffill(limit=2)
    factor = (aligned / monthly).clip(upper=0.2)
    factor = factor.reindex(closes.index, method="ffill")
    return factor.reindex(index=closes.index, columns=closes.columns)
'''


def _index_symbol(data: dict[str, Any]) -> str:
    index = data.get("index")
    if isinstance(index, dict):
        instrument = index.get("instrument")
        if isinstance(instrument, dict):
            symbol = instrument.get("symbol") or instrument.get("displaySymbol")
            if symbol:
                return str(symbol)
        if index.get("symbol"):
            return str(index["symbol"])
    raise ValueError("Archive signal has no index universe symbol.")


def _run_settings(source: dict[str, Any]) -> dict[str, Any]:
    leave_out = source.get("leaveOut") if isinstance(source.get("leaveOut"), dict) else {}
    grouping = source.get("grouping") if isinstance(source.get("grouping"), dict) else {}
    new_listings = bool(leave_out.get("newListings", True))
    illiquid = bool(leave_out.get("illiquid", False))
    extremes = source.get("extremes") if source.get("extremes") in {"mad3", "pct1", "none"} else "mad3"
    scale = source.get("scale") if source.get("scale") in {"none", "zscore", "rank"} else "zscore"
    neutralize = source.get("neutralize") if source.get("neutralize") in {
        "none", "industry", "size", "industry+size"} else "none"
    return {
        "holding": int(source.get("holding", 20)),
        "delay": int(source.get("delay", 1)),
        "groups": int(grouping.get("count", 5)),
        "costBps": float(source.get("costBps", 5.0)),
        "borrowPct": float(source.get("borrowPct", 0.3)),
        "extremes": extremes,
        "scale": scale,
        "neutralize": neutralize,
        "filters": {
            "halted": bool(leave_out.get("halted", True)),
            "newListingDays": 60 if new_listings else 0,
            "illiquidPercentile": 0.2 if illiquid else 0.0,
        },
    }


def _find_code(archive: Path, library_dir: Path, meta: dict[str, Any]) -> tuple[str, str]:
    code_meta = meta.get("code") if isinstance(meta.get("code"), dict) else None
    entry = str((code_meta or {}).get("entry") or "factor.py")
    candidates = [library_dir / "frozen" / "source" / entry]
    for object_dir in sorted((archive / "objects").glob("factor-*")):
        if object_dir.is_dir():
            candidate = object_dir / entry
            if candidate.is_file():
                candidates.append(candidate)
    for path in candidates:
        if path.is_file():
            text = path.read_text(encoding="utf-8-sig")
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            return text, digest
    raise FileNotFoundError(f"Archived factor source {entry} was not found under {archive}")


def load_archive_specs(archive_dir: Path) -> list[dict[str, Any]]:
    """Read the archive strictly read-only and return the three desired v0.3.5 signal specifications."""
    archive = Path(archive_dir)
    if not archive.is_dir():
        raise FileNotFoundError(f"Archive directory not found: {archive}")
    wanted = {item_name: key for key, item_name in TARGET_ITEMS}
    latest: dict[str, tuple[int, Path, dict[str, Any]]] = {}
    for meta_path in sorted((archive / "library").glob("*/meta.json")):
        doc = json.loads(meta_path.read_text(encoding="utf-8"))
        name = doc.get("itemName")
        if name not in wanted:
            continue
        version = int(doc.get("version") or 0)
        if name not in latest or version > latest[name][0]:
            latest[name] = (version, meta_path.parent, doc)
    specs: list[dict[str, Any]] = []
    for key, item_name in TARGET_ITEMS:
        if item_name not in latest:
            raise FileNotFoundError(f"Archived library item {item_name!r} was not found under {archive}")
        version, library_dir, doc = latest[item_name]
        meta = doc.get("meta") or {}
        settings = meta.get("settings") if isinstance(meta.get("settings"), dict) else {}
        archive_data = meta.get("data") if isinstance(meta.get("data"), dict) else {}
        formula = meta.get("formula") or settings.get("formula") or None
        mode = "formula" if formula else "code"
        code = None
        source_digest = None
        archive_digest = None
        if mode == "code":
            _archive_code, archive_file_digest = _find_code(archive, library_dir, meta)
            archive_digest = (meta.get("code") or {}).get("digest")
            if key == "dividend_yield":
                code = DIVIDEND_YIELD_SIGNAL_CODE
            else:
                raise ValueError(f"No v0.3.5 migration mapping for archived code signal {item_name!r}")
            source_digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        else:
            code = None
            source_digest = hashlib.sha256(str(formula).encode("utf-8")).hexdigest()
        data: dict[str, Any] = {
            "index": {"symbol": _index_symbol(archive_data)},
            "timeframe": str(archive_data.get("timeframe") or "1d"),
            "adjustment": "split_dividend",
        }
        if archive_data.get("since"):
            data["since"] = str(archive_data["since"])
        if mode == "code":
            data["extras"] = ["corporate_actions"]
        spec_settings = {
            "mode": mode,
            "formula": formula,
            "data": data,
            "params": {},
            "run": _run_settings(settings),
            "libraryInputs": {},
        }
        specs.append({
            "key": key,
            "name": item_name,
            "sourceVersionId": doc.get("versionId"),
            "sourceVersion": version,
            "mode": mode,
            "formula": formula,
            "code": code,
            "settings": spec_settings,
            "sourceDigest": source_digest,
            "archiveDigest": archive_digest,
        })
    return specs


def _desired_settings(spec: dict[str, Any]) -> dict[str, Any]:
    from modules.quant.backend.adapters.signal import SignalAdapter

    adapter = SignalAdapter()
    return adapter.validate_settings(dict(spec["settings"]), mode=spec["mode"])


def _object_matches(spec: dict[str, Any], existing: dict[str, Any]) -> bool:
    if existing.get("mode") != spec["mode"]:
        return False
    if existing.get("settings") != _desired_settings(spec):
        return False
    if spec["mode"] == "code":
        directory = existing.get("directory")
        entry = existing.get("entry") or "signal.py"
        if not directory:
            return False
        path = Path(directory) / entry
        if not path.is_file():
            return False
        try:
            if path.read_text(encoding="utf-8-sig") != spec["code"]:
                return False
        except OSError:
            return False
    return True


def _read_target_objects(quant_data_dir: Path, workspace_id: str) -> list[dict[str, Any]]:
    db_path = Path(quant_data_dir) / "work-records.sqlite3"
    if not db_path.is_file():
        return []
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT content FROM records WHERE kind='qobject'").fetchall()
    finally:
        connection.close()
    objects = []
    for (content,) in rows:
        try:
            obj = json.loads(content)
        except (TypeError, ValueError):
            continue
        if obj.get("kind") == "signal" and not obj.get("deleted") and obj.get("workspaceId") == workspace_id:
            objects.append(obj)
    return objects


def plan_migration(specs: list[dict[str, Any]], quant_data_dir: Path, workspace_id: str) -> list[dict[str, Any]]:
    existing_objects = _read_target_objects(quant_data_dir, workspace_id)
    plan = []
    for spec in specs:
        matches = sorted((obj for obj in existing_objects if obj.get("name") == spec["name"]),
                         key=lambda obj: str(obj.get("id")))
        if not matches:
            plan.append({**{k: spec[k] for k in ("key", "name", "mode", "sourceVersionId")},
                         "action": "create", "objectId": None, "reason": "missing"})
            continue
        existing = matches[0]
        action = "unchanged" if _object_matches(spec, existing) else "update"
        item = {**{k: spec[k] for k in ("key", "name", "mode", "sourceVersionId")},
                "action": action, "objectId": existing.get("id")}
        if len(matches) > 1:
            item["duplicates"] = [obj.get("id") for obj in matches[1:]]
        if action == "update":
            item["reason"] = "settings_or_code_differ"
        plan.append(item)
    return plan


class _ScriptCtx:
    """Minimal platform context for the Quant object-store public handlers (no Host needed)."""

    def __init__(self, quant_data_dir: Path, workspace_id: str, user_dir: Path | None = None):
        self.data_dir = Path(quant_data_dir)
        self.user_dir = Path(user_dir) if user_dir is not None else self.data_dir.parent / "user"
        self.handlers: dict[str, Any] = {}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._workspace = workspace_id

    def workspace(self) -> str:
        return self._workspace

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))

    def register_workspace_closer(self, fn: Any) -> None:
        return None

    async def developer(self, name: str, payload: dict[str, Any]) -> None:
        return None


def _default_user_dir(quant_data_dir: Path) -> Path:
    """Where the Host gives Quant its user files; production points at user/module-files/quant."""
    data_dir = Path(quant_data_dir)
    if data_dir.resolve() == DEFAULT_QUANT_DATA.resolve():
        return ROOT / "user" / "module-files" / "quant"
    return data_dir.parent / "user"


async def execute_migration(specs: list[dict[str, Any]], quant_data_dir: Path,
                            workspace_id: str, user_dir: Path | None = None) -> list[dict[str, Any]]:
    from modules.quant.backend import edit_files
    from modules.quant.backend.object_routes import Services, handle_actions
    from modules.quant.backend.work_records import WorkRecords

    data_dir = Path(quant_data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    ctx = _ScriptCtx(data_dir, workspace_id, user_dir if user_dir is not None else _default_user_dir(data_dir))
    records = WorkRecords(data_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)
    results: list[dict[str, Any]] = []
    try:
        existing_objects = services.store.list(scope="workspace", kind="signal")
        for spec in specs:
            matches = sorted((obj for obj in existing_objects if obj.get("name") == spec["name"]),
                             key=lambda obj: str(obj.get("id")))
            if not matches:
                payload: dict[str, Any] = {
                    "kind": "signal",
                    "name": spec["name"],
                    "mode": spec["mode"],
                    "data": spec["settings"]["data"],
                    "run": spec["settings"]["run"],
                    "params": {},
                    "libraryInputs": {},
                }
                if spec["mode"] == "formula":
                    payload["formula"] = spec["formula"]
                else:
                    payload["code"] = spec["code"]
                created = await ctx.handlers["create_object"](payload, None)
                results.append({"key": spec["key"], "name": spec["name"], "action": "created",
                                "objectId": created.get("objectId") or created.get("id"),
                                "version": created.get("version")})
                existing_objects = services.store.list(scope="workspace", kind="signal")
                continue
            existing = matches[0]
            item = {"key": spec["key"], "name": spec["name"], "objectId": existing.get("id")}
            if len(matches) > 1:
                item["duplicates"] = [obj.get("id") for obj in matches[1:]]
            if _object_matches(spec, existing):
                results.append({**item, "action": "unchanged", "version": existing.get("version")})
                continue
            update: dict[str, Any] = {
                "objectId": existing["id"],
                "expectedVersion": existing.get("version"),
                "name": spec["name"],
                "mode": spec["mode"],
                "data": spec["settings"]["data"],
                "run": spec["settings"]["run"],
                "params": {},
                "libraryInputs": {},
            }
            if spec["mode"] == "formula":
                update["formula"] = spec["formula"]
            else:
                update["code"] = spec["code"]
                update["expectedProjectDigest"] = edit_files.project_digest(existing)
            updated = await ctx.handlers["update_object"](update, None)
            results.append({**item, "action": "updated",
                            "objectId": updated.get("objectId") or existing["id"],
                            "version": updated.get("version")})
    finally:
        await services.close()
        records.close()
    return results


def migrate(*, archive_dir: Path = DEFAULT_ARCHIVE, quant_data_dir: Path = DEFAULT_QUANT_DATA,
            workspace_id: str = DEFAULT_WORKSPACE, dry_run: bool = False,
            user_dir: Path | None = None) -> dict[str, Any]:
    specs = load_archive_specs(archive_dir)
    if dry_run:
        items = plan_migration(specs, Path(quant_data_dir), workspace_id)
    else:
        items = asyncio.run(execute_migration(specs, Path(quant_data_dir), workspace_id, user_dir))
    counts: dict[str, int] = {}
    for item in items:
        counts[item["action"]] = counts.get(item["action"], 0) + 1
    return {
        "dryRun": bool(dry_run),
        "archive": str(Path(archive_dir)),
        "quantDataDir": str(Path(quant_data_dir)),
        "workspaceId": workspace_id,
        "userDir": str(Path(user_dir) if user_dir is not None else _default_user_dir(Path(quant_data_dir))),
        "items": items,
        "counts": counts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate archived Quant v0.3 core A-share factors into Quant v0.3.5 signals.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and report planned actions without writing.")
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE, help="Archive directory (read-only).")
    parser.add_argument("--quant-data-dir", type=Path, default=DEFAULT_QUANT_DATA,
                        help="Quant module data directory (default: production store).")
    parser.add_argument("--workspace-id", default=DEFAULT_WORKSPACE, help="Quant workspace id.")
    parser.add_argument("--user-dir", type=Path, default=None,
                        help="Quant user-files directory (default: user/module-files/quant for production store).")
    parser.add_argument("--json", action="store_true", help="Print the summary as JSON.")
    args = parser.parse_args(argv)
    try:
        summary = migrate(archive_dir=args.archive, quant_data_dir=args.quant_data_dir,
                          workspace_id=args.workspace_id, dry_run=args.dry_run, user_dir=args.user_dir)
    except (FileNotFoundError, ValueError) as error:
        if args.json:
            print(json.dumps({"error": str(error)}, ensure_ascii=False))
        else:
            print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if summary["dryRun"] else "MIGRATE"
        print(f"{mode} archive={summary['archive']} quant={summary['quantDataDir']} workspace={summary['workspaceId']}")
        for item in summary["items"]:
            extra = f" objectId={item.get('objectId')}" if item.get("objectId") else ""
            print(f"  [{item['action']}] {item['name']} ({item['mode']}, source {item['sourceVersionId']}){extra}")
        print("counts: " + ", ".join(f"{key}={value}" for key, value in sorted(summary["counts"].items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
