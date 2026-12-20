#!/usr/bin/env python3
"""Backfill point-in-time A-share quarterly reports (``research/financials``) from Eastmoney's 业绩报表.

Standalone and resumable; it never talks to the running Host and never touches Baostock, so it can run while the
weekly Baostock alignment is in flight. One report period costs ~13 HTTP requests for the whole market (500 rows a
page), fetched at a strict 1 request/second (Eastmoney bans an IP for ~20 hours above that); raw pages are cached
under ``--raw`` so a rerun only asks for what is missing.

For every instrument that was a CSI 300 or CSI 500 member at any time in the panel window it writes
``data/store/modules/market/research/financials/<instrumentId>.json`` in Market's document shape
(``source``/``fetchedAt``/``revision``/``rows``) with the ``financials`` schema rows produced by
``modules.market.backend.sources.eastmoney`` (the same code the module's Eastmoney source uses through the Host):

* year-to-date metrics exactly as reported (``em:PARENT_NETPROFIT``, ``em:BASIC_EPS``, ``em:WEIGHTAVG_ROE``,
  ``em:BPS``, ``em:MGJYXJJE``, ``em:YOYNI``, ...), ``periodKind`` Q1/H1/9M/FY;
* derived trailing-twelve-month rows (``em:*_TTM``, ``periodKind`` TTM) whose ``knownAt`` is the latest component's;
* ``knownAt`` = publication instant (``EITIME``), else the announcement date after the close, else the statutory
  deadline — never the period end.

    .venv/bin/python -m scripts.market_financials_backfill [--dry-run] [--no-fetch] [--raw DIR] [--periods 2025-09-30 ...]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modules.market.backend.sources.eastmoney import (  # noqa: E402
    DATACENTER_URL,
    TTM_PERIOD_KIND,
    _performance_key,
    financials_rows,
    financials_ttm_rows,
    performance_report_params,
    report_periods,
)
from scripts.style_study_panel import ReadOnlyMarketPanel  # noqa: E402

FINANCIALS_DIR = REPO_ROOT / "data/store/modules/market/research/financials"
UNIVERSE_INDICES = ("000300.SH", "000905.SH")
PANEL_START = "2017-06-01"  # the study window starts 2019-01; members from 2017-06 on cover every report it can see


def _now_ns() -> int:
    return time.time_ns()


def _fetch_period(
    client: httpx.Client, period: str, raw_dir: Path, *, no_fetch: bool, dry_run: bool, pace: float
) -> list[dict[str, Any]]:
    """Every report row of one period, from the raw page cache when present, else from Eastmoney (paced)."""
    items: list[dict[str, Any]] = []
    page = 1
    pages = 1
    requests = 0
    while page <= pages:
        path = raw_dir / f"{period}_{page:02d}.json"
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
        elif no_fetch or dry_run:
            return items if items else []
        else:
            time.sleep(pace)
            response = client.get(DATACENTER_URL, params=performance_report_params(period, page))
            response.raise_for_status()
            payload = response.json()
            requests += 1
            raw_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        result = payload.get("result") if isinstance(payload, dict) else None
        data = (result or {}).get("data") if isinstance(result, dict) else None
        if not isinstance(data, list) or not data:
            break
        items.extend(data)
        pages = max(pages, int((result or {}).get("pages") or 1))
        page += 1
    if requests:
        print(f"      {period}: {len(items)} rows, {requests} request(s)", flush=True)
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--raw",
        default=str(REPO_ROOT / "output/route-b-backfill/raw"),
        help="raw page cache directory",
    )
    parser.add_argument(
        "--periods",
        action="append",
        default=None,
        help="restrict to these period ends (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="fetch/cache only; write nothing under data/store"
    )
    parser.add_argument("--no-fetch", action="store_true", help="use cached pages only")
    parser.add_argument(
        "--pace", type=float, default=1.05, help="seconds between Eastmoney requests (>= 1.0)"
    )
    args = parser.parse_args()
    pace = max(1.0, args.pace)
    raw_dir = Path(args.raw)

    universe: dict[str, str] = {}  # SECUCODE-style key -> instrumentId
    symbols: dict[str, str] = {}
    for index_symbol in UNIVERSE_INDICES:
        panel = ReadOnlyMarketPanel(index_symbol, panel_start=PANEL_START)
        for col, iid in enumerate(panel.iids):
            key = _performance_key(panel.symbols[col])
            universe.setdefault(key, iid)
            symbols.setdefault(key, panel.symbols[col])
    print(f"universe: {len(universe)} instruments (CSI 300 ∪ CSI 500 members since {PANEL_START})")

    periods = args.periods or report_periods(None, None)
    print(f"periods: {len(periods)} ({periods[0]} .. {periods[-1]})")
    by_period: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    with httpx.Client(
        timeout=30.0, trust_env=False, headers={"User-Agent": "Mozilla/5.0 talyx-research"}
    ) as client:
        for period in periods:
            items = _fetch_period(
                client, period, raw_dir, no_fetch=args.no_fetch, dry_run=args.dry_run, pace=pace
            )
            by_period[period] = {
                _performance_key(str(item.get("SECUCODE") or "")): item for item in items
            }

    written = with_rows = with_ttm = 0
    missing: list[str] = []
    fetched_at = _now_ns()
    for key, iid in universe.items():
        ytd_rows: list[dict[str, Any]] = []
        for period in periods:
            item = by_period.get(period, {}).get(key)
            if item is not None:
                ytd_rows.extend(financials_rows(item))
        rows = [*ytd_rows, *financials_ttm_rows(ytd_rows)]
        rows.sort(key=lambda r: (int(r["periodEnd"]), r["metric"], int(r["knownAt"])))
        if rows:
            with_rows += 1
            with_ttm += any(r["periodKind"] == TTM_PERIOD_KIND for r in rows)
        else:
            missing.append(symbols[key])
        if args.dry_run:
            continue
        path = FINANCIALS_DIR / f"{iid}.json"
        previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        revision = (
            int(previous["revision"]) + 1
            if previous is not None and rows
            else (int(previous["revision"]) if previous else 1)
        )
        document = {
            "source": "eastmoney",
            "fetchedAt": fetched_at,
            "rows": rows,
            "revision": revision,
        }
        FINANCIALS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        written += 1
    print(
        f"instruments with report rows: {with_rows}/{len(universe)}; with TTM rows: {with_ttm}; "
        f"documents {'would write' if args.dry_run else 'written'}: {written if not args.dry_run else with_rows}"
    )
    if missing:
        print(f"no report rows for {len(missing)} instruments, e.g. {sorted(missing)[:15]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
