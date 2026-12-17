#!/usr/bin/env python
"""Market data refresh driven by systemd user timers (no LLM involved).

daily  : active pool — CSI500 + CSI300 members and the ETF list — bars 1d + actions,
         last 15 days (Market only fetches what is missing, so the window is a buffer).
shares : active pool — CSI500 + CSI300 members' missing total shares documents.
weekly : whole A-share universe (ALL.SH members) bars 1d + actions from 2018-01-01.
us     : every instrument that already has stored series locally on the US venue,
         bars 1d + actions, last 15 days (Yahoo has no request budget to stay under).

Calls the running Host over its MCP endpoint; never parallel (Baostock forbids
concurrency). Progress and outcomes land in output/logs/market-update.log.
Usage: market_daily_update.py daily|shares|weekly|us|smoke
"""
import asyncio
import fcntl
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

for key in ("no_proxy", "NO_PROXY"):
    os.environ[key] = os.environ.get(key, "").replace(",[::1]", "").replace("[::1],", "")

WS = "8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0"
URL = f"http://127.0.0.1:8000/mcp/workspaces/{WS}"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, "output", "logs", "market-update.log")
LOCK = os.path.join(ROOT, "output", "logs", "market-update.lock")
SERIES = os.path.join(ROOT, "data", "store", "modules", "market", "series")

DAILY_INDEX = ["000905.SH", "000300.SH"]
DAILY_SYMBOLS = ["510300.SH", "159915.SZ"]
WEEKLY_INDEX = "ALL.SH"
DATA = [{"kind": "bars", "timeframe": "1d"}, {"kind": "actions"}]
POLL_SECONDS = 20
DAILY_DEADLINE = 3 * 3600
WEEKLY_DEADLINE = 9 * 3600
US_DEADLINE = 4 * 3600
TZ = timezone(timedelta(hours=8))


def log(message: str) -> None:
    line = f"{datetime.now(TZ).isoformat(timespec='seconds')} {message}"
    print(line, flush=True)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


async def run_call(session, tool: str, args: dict):
    result = await session.call_tool(tool, args)
    text = result.content[0].text if result.content else "{}"
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text}


async def fetch_and_wait(session, name: str, request: dict, deadline_seconds: int,
                         state: dict | None = None) -> bool:
    """Start one fetch and poll its task to completion. Returns True when completed."""
    started = time.monotonic()
    task = await run_call(session, "market_fetch", request)
    task_id = task.get("taskId")
    if not task_id:
        log(f"{name} ERROR no taskId in response: {json.dumps(task, ensure_ascii=False)[:200]}")
        return False
    while True:
        status = await run_call(session, "platform_tasks_get", {"taskId": task_id})
        state_name = status.get("state")
        if state_name == "completed":
            body = status.get("result") or {}
            took = round(time.monotonic() - started)
            failures = body.get("failureCount")
            log(f"{name} completed instruments={body.get('instruments')} "
                f"completed={body.get('completed')} failures={failures} rows={body.get('rows')} took={took}s")
            if failures:
                counts = body.get("failureCounts") or {}
                log(f"{name} failure detail: {json.dumps(counts, ensure_ascii=False)[:300]}")
            return True
        if state_name in ("failed", "cancelled") or status.get("error"):
            log(f"{name} {state_name}: {json.dumps(status.get('error') or status, ensure_ascii=False)[:300]}")
            return False
        if time.monotonic() - started > deadline_seconds:
            log(f"{name} TIMEOUT after {deadline_seconds}s in state={state_name}; "
                f"task {task_id} keeps running server-side")
            if state is not None:
                state["timed_out"] = True
            return False
        await asyncio.sleep(POLL_SECONDS)


async def run_batch(session, requests: list[tuple[str, dict]], deadline_seconds: int) -> bool:
    """Run requests strictly serially; a deadline timeout aborts all later same-source requests."""
    ok = True
    for position, (name, request) in enumerate(requests):
        state: dict = {}
        done = await fetch_and_wait(session, name, request, deadline_seconds, state)
        if not done:
            ok = False
            if state.get("timed_out"):
                remaining = len(requests) - position - 1
                log(f"{name} timed out; aborting {remaining} remaining request(s) to avoid overlapping the server task")
                break
    return ok


async def stored_us_instruments(session) -> list[str]:
    """InstrumentIds of the stored local series that belong to the US venue."""
    ids = sorted(name for name in os.listdir(SERIES) if name.startswith("vi2_"))
    us = []
    for at in range(0, len(ids), 500):
        cursor = None
        while True:  # instruments_get pages small no matter the batch; follow nextCursor
            request: dict = {"symbols": ids[at:at + 500]}
            if cursor:
                request["cursor"] = cursor
            answer = await run_call(session, "market_instruments_get", request)
            for item in answer.get("items", []):
                record = item.get("instrument") or {}
                if record.get("venueId") == "US" and record.get("instrumentId"):
                    us.append(record["instrumentId"])
            cursor = answer.get("nextCursor")
            if not cursor:
                break
    return us


def build_requests(mode: str, today: datetime) -> list[tuple[str, dict]]:
    """Requests for one script mode; ``shares`` fills missing share-count documents per index."""
    requests: list[tuple[str, dict]] = []
    if mode == "daily":
        start = (today - timedelta(days=15)).strftime("%Y-%m-%d")
        for symbol in DAILY_INDEX:
            requests.append((f"daily[{symbol}] members", {"index": {"symbol": symbol}, "data": DATA, "start": start}))
        requests.append((f"daily[{'+'.join(DAILY_SYMBOLS)}] symbols",
                         {"symbols": DAILY_SYMBOLS, "data": DATA, "start": start}))
    elif mode == "shares":
        shares_start = f"{today.year - 2}-01-01"
        for symbol in DAILY_INDEX:
            requests.append((f"shares[{symbol}] members",
                             {"index": {"symbol": symbol}, "data": [{"kind": "shares"}], "start": shares_start}))
    elif mode == "weekly":
        requests.append(("weekly[ALL.SH] members",
                         {"index": {"symbol": WEEKLY_INDEX}, "data": DATA, "start": "2018-01-01"}))
    elif mode == "us":
        pass  # targets come from the locally stored series once the session is up
    elif mode == "smoke":
        requests.append(("smoke[510300.SH]", {"symbols": ["510300.SH"], "data": DATA, "start": "2026-12-01"}))
    return requests


async def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "daily"
    if mode == "--shares":
        mode = "shares"
    today = datetime.now(TZ)
    if mode == "daily" and today.weekday() >= 5:
        log("daily skipped: weekend")
        return 0

    requests = build_requests(mode, today)
    if mode not in {"daily", "shares", "weekly", "us", "smoke"}:
        log(f"unknown mode {mode!r}")
        return 2

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async with streamablehttp_client(URL) as (reader, writer, _):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            if mode == "us":
                us = await stored_us_instruments(session)
                if not us:
                    log("us ERROR no stored US instruments found under the series store")
                    return 1
                log(f"us refresh pool: {len(us)} stored US instruments")
                return 0 if await fetch_and_wait(
                    session, "us[stored]",
                    {"symbols": us, "data": DATA,
                     "start": (today - timedelta(days=15)).strftime("%Y-%m-%d")},
                    US_DEADLINE) else 1
            deadline = WEEKLY_DEADLINE if mode == "weekly" else DAILY_DEADLINE
            ok = await run_batch(session, requests, deadline)
    return 0 if ok else 1


if __name__ == "__main__":
    lock_handle = open(LOCK, "w")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another update run holds the lock; exiting")
        raise SystemExit(0)
    raise SystemExit(asyncio.run(main()))
