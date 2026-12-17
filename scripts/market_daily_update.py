#!/usr/bin/env python
"""Market data refresh driven by systemd user timers (no LLM involved).

daily       : active pool — CSI500 + CSI300 current members and the ETF list — incremental bars 1d
              plus actions over the recent 15-day buffer. Market fills only what is missing and its
              jobs skip the duplicate bars-triggered actions fill when an explicit actions item is
              present, so each stock still makes one bars query, strictly serially.
shares      : active pool — CSI500 + CSI300 current members' missing total shares documents.
maintenance : weekly / index-rebalance maintenance — active pool full actions review (from
              2018-01-01) plus missing total shares for index members.
weekly      : whole A-share universe (ALL.SH members) bars 1d + actions from 2018-01-01.
us          : every instrument that already has stored series locally on the US venue,
              bars 1d + actions, last 15 days (Yahoo has no request budget to stay under).

Calls the running Host over its MCP endpoint; never parallel (Baostock forbids
concurrency). Progress and outcomes land in output/logs/market-update.log.
Usage: market_daily_update.py daily|shares|maintenance|weekly|us|smoke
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
FULL_ACTIONS_START = "2018-01-01"
POLL_SECONDS = 20
# Nightly active-pool update must finish inside one hour (theoretical incremental budget:
# ~802 instruments x (1 bars page + 1 adjust-factor page) = ~1604 requests at 30 RPM ≈ 54 min).
DAILY_DEADLINE = 3600
MAINTENANCE_DEADLINE = 3 * 3600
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


async def fetch_and_wait(session, name: str, request: dict, deadline_seconds: float,
                         state: dict | None = None) -> bool:
    """Start one fetch and poll its task to completion. Returns True when completed."""
    started = time.monotonic()
    log(f"{name} start deadline={round(deadline_seconds)}s")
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
                f"completed={body.get('completed')} failures={failures} "
                f"rows={body.get('rows')} took={took}s")
            if failures:
                counts = body.get("failureCounts") or {}
                log(f"{name} failure detail: {json.dumps(counts, ensure_ascii=False)[:300]}")
            if state is not None:
                state["stats"] = {
                    "instruments": body.get("instruments"),
                    "completed": body.get("completed"),
                    "failures": failures,
                    "rows": body.get("rows"),
                    "took": took,
                }
            return True
        if state_name in ("failed", "cancelled") or status.get("error"):
            log(f"{name} {state_name} after {round(time.monotonic() - started)}s: "
                f"{json.dumps(status.get('error') or status, ensure_ascii=False)[:300]}")
            return False
        if time.monotonic() - started > deadline_seconds:
            log(f"{name} TIMEOUT after {round(deadline_seconds)}s in state={state_name}; "
                f"task {task_id} keeps running server-side")
            if state is not None:
                state["timed_out"] = True
            return False
        await asyncio.sleep(POLL_SECONDS)


async def run_batch(session, requests: list[tuple[str, dict]], deadline_seconds: float) -> bool:
    """Run requests strictly serially inside one overall deadline; a timeout aborts all later same-source requests."""
    ok = True
    batch_started = time.monotonic()
    completed = 0
    for position, (name, request) in enumerate(requests):
        remaining = deadline_seconds - (time.monotonic() - batch_started)
        if remaining <= 0:
            ok = False
            log(f"{name} skipped: batch deadline {round(deadline_seconds)}s exhausted")
            break
        state: dict = {}
        done = await fetch_and_wait(session, name, request, remaining, state)
        if done:
            completed += 1
            continue
        ok = False
        if state.get("timed_out"):
            remaining_requests = len(requests) - position - 1
            log(f"{name} timed out; aborting {remaining_requests} remaining request(s) "
                f"to avoid overlapping the server task")
            break
    log(f"batch summary requests={len(requests)} completed={completed} ok={ok} "
        f"total_took={round(time.monotonic() - batch_started)}s")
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
    """Requests for one script mode, always strictly serial and never duplicating bars/actions for one stock."""
    requests: list[tuple[str, dict]] = []
    day = today.strftime("%Y-%m-%d")
    if mode == "daily":
        start = (today - timedelta(days=15)).strftime("%Y-%m-%d")
        # ``at`` selects only the current members: historical rebalance dropouts are not refreshed nightly.
        # Both kinds must stay in the receipt for Stage 1's forward_ready gate; Market's bars item skips its
        # implicit fill_actions when the same job carries this explicit actions item, so requests do not double.
        for symbol in DAILY_INDEX:
            requests.append((f"daily[{symbol}] members",
                             {"index": {"symbol": symbol, "at": day}, "data": DATA, "start": start}))
        requests.append((f"daily[{'+'.join(DAILY_SYMBOLS)}] symbols",
                         {"symbols": DAILY_SYMBOLS, "data": DATA, "start": start}))
    elif mode == "shares":
        shares_start = f"{today.year - 2}-01-01"
        for symbol in DAILY_INDEX:
            requests.append((f"shares[{symbol}] members",
                             {"index": {"symbol": symbol, "at": day}, "data": [{"kind": "shares"}],
                              "start": shares_start}))
    elif mode == "maintenance":
        shares_start = f"{today.year - 2}-01-01"
        for symbol in DAILY_INDEX:
            requests.append((f"maintenance[{symbol}] actions",
                             {"index": {"symbol": symbol, "at": day}, "data": [{"kind": "actions"}],
                              "start": FULL_ACTIONS_START}))
        for symbol in DAILY_INDEX:
            requests.append((f"maintenance[{symbol}] shares",
                             {"index": {"symbol": symbol, "at": day}, "data": [{"kind": "shares"}],
                              "start": shares_start}))
    elif mode == "weekly":
        requests.append(("weekly[ALL.SH] members",
                         {"index": {"symbol": WEEKLY_INDEX}, "data": DATA, "start": FULL_ACTIONS_START}))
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
    if mode not in {"daily", "shares", "maintenance", "weekly", "us", "smoke"}:
        log(f"unknown mode {mode!r}")
        return 2
    log(f"{mode} plan: {len(requests)} serial request(s); today={today.strftime('%Y-%m-%d')}")

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    started = time.monotonic()
    async with streamablehttp_client(URL) as (reader, writer, _):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            if mode == "us":
                us = await stored_us_instruments(session)
                if not us:
                    log("us ERROR no stored US instruments found under the series store")
                    return 1
                log(f"us refresh pool: {len(us)} stored US instruments")
                ok = await fetch_and_wait(
                    session, "us[stored]",
                    {"symbols": us, "data": DATA,
                     "start": (today - timedelta(days=15)).strftime("%Y-%m-%d")},
                    US_DEADLINE)
                log(f"us finished ok={ok} total_took={round(time.monotonic() - started)}s")
                return 0 if ok else 1
            deadlines = {
                "daily": DAILY_DEADLINE,
                "shares": MAINTENANCE_DEADLINE,
                "maintenance": MAINTENANCE_DEADLINE,
                "weekly": WEEKLY_DEADLINE,
            }
            deadline = deadlines.get(mode, DAILY_DEADLINE)
            ok = await run_batch(session, requests, deadline)
            log(f"{mode} finished ok={ok} total_took={round(time.monotonic() - started)}s")
    return 0 if ok else 1


if __name__ == "__main__":
    lock_handle = open(LOCK, "w")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another update run holds the lock; exiting")
        raise SystemExit(0) from None
    raise SystemExit(asyncio.run(main()))
