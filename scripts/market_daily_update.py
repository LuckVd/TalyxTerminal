#!/usr/bin/env python
"""Market data refresh driven by systemd user timers (no LLM involved).

daily       : active pool — CSI500 and CSI300 current members, plus the ETF list — incremental bars 1d
              plus actions over the recent 15-day buffer. Market fills only what is missing and its
              jobs skip the duplicate bars-triggered actions fill when an explicit actions item is
              present, so each stock still makes one bars query, strictly serially.
shares      : active pool — CSI500 and CSI300 current members' missing total shares documents.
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
# Nightly active-pool update (CSI 500 + CSI 300 + 2 ETFs, strictly serial on Baostock).
# Real-world Baostock latency + adjust_factor/dividend queries take ~2-2.7h per broad index; adding CSI 300
# keeps margin for slow responses and ETF updates within the 11h systemd TimeoutStartSec recommendation.
DAILY_DEADLINE = 10 * 3600
MAINTENANCE_DEADLINE = 14 * 3600
WEEKLY_DEADLINE = 16 * 3600
US_DEADLINE = 4 * 3600
TAIL_RETRY_MAX_ROUNDS = 2
TAIL_RETRY_MAX_SYMBOLS = 30
TAIL_RETRY_WAIT_SECONDS = 5
TRANSIENT_FAILURE_CODES = frozenset({"source_unavailable", "timeout", "rate_limited"})
JOBS_DIR = os.path.join(ROOT, "data", "store", "modules", "market", "jobs")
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


def _extract_transient_failed_symbols(body: dict) -> list[str]:
    """Collect unique symbols that failed with a transient error code from a completed market_fetch result."""
    failures = body.get("failures") or []
    failure_count = int(body.get("failureCount") or 0)
    if failure_count <= 0:
        return []
    # If result truncated failures (>20), inspect the persisted local job JSON when available.
    job_id = body.get("jobId")
    items_source = failures
    if isinstance(job_id, str) and job_id and failure_count > len(failures):
        job_path = os.path.join(JOBS_DIR, f"{job_id}.json")
        if os.path.isfile(job_path):
            try:
                with open(job_path, encoding="utf-8") as handle:
                    record = json.load(handle)
                items_source = [
                    {"target": item.get("target"), "problem": item.get("problem")}
                    for item in (record.get("items") or [])
                    if item.get("state") == "failed"
                ]
            except (OSError, ValueError):
                items_source = failures
    symbols: list[str] = []
    seen: set[str] = set()
    for entry in items_source:
        if not isinstance(entry, dict):
            continue
        code = ((entry.get("problem") or {}).get("code") or "").strip()
        if code not in TRANSIENT_FAILURE_CODES:
            continue
        target = str(entry.get("target") or "").strip()
        if target and target not in seen:
            seen.add(target)
            symbols.append(target)
    return symbols


async def fetch_and_wait(session, name: str, request: dict, deadline_seconds: float,
                         state: dict | None = None, *, retry_tail: bool = True) -> bool:
    """Start one fetch and poll its task to completion. Optionally runs strictly serial tail retries for transient failures."""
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
            failures = int(body.get("failureCount") or 0)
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
                    "jobId": body.get("jobId"),
                }
            if failures > 0 and retry_tail and request.get("data"):
                retry_symbols = _extract_transient_failed_symbols(body)
                all_transient = sum(int(v) for k, v in counts.items()
                                    if k in TRANSIENT_FAILURE_CODES) == failures
                for attempt in range(1, TAIL_RETRY_MAX_ROUNDS + 1):
                    if not retry_symbols or len(retry_symbols) > TAIL_RETRY_MAX_SYMBOLS:
                        break
                    remaining = deadline_seconds - (time.monotonic() - started)
                    if remaining <= 60:
                        log(f"{name} tail-retry skipped: remaining deadline {round(remaining)}s too small")
                        break
                    log(f"{name} tail-retry round={attempt} symbols={len(retry_symbols)}: {','.join(retry_symbols[:10])}")
                    if TAIL_RETRY_WAIT_SECONDS > 0:
                        await asyncio.sleep(TAIL_RETRY_WAIT_SECONDS)
                    retry_req: dict = {"symbols": retry_symbols, "data": request["data"]}
                    if request.get("start"):
                        retry_req["start"] = request["start"]
                    if request.get("end"):
                        retry_req["end"] = request["end"]
                    retry_state: dict = {}
                    retry_done = await fetch_and_wait(
                        session, f"{name} retry#{attempt}", retry_req,
                        remaining - TAIL_RETRY_WAIT_SECONDS, retry_state, retry_tail=False,
                    )
                    if retry_state.get("timed_out"):
                        if state is not None:
                            state["timed_out"] = True
                        return False
                    if not retry_done and not retry_state.get("rawBody"):
                        return False
                    retry_failures = int((retry_state.get("stats") or {}).get("failures") or 0)
                    if retry_failures == 0 and retry_done:
                        log(f"{name} tail-retry round={attempt} recovered all {len(retry_symbols)} symbol(s)")
                        if all_transient:
                            failures = 0
                        if failures == 0 and state is not None and "stats" in state:
                            state["stats"]["failures"] = 0
                            state["stats"]["tailRecovered"] = len(retry_symbols)
                        break
                    retry_body = retry_state["rawBody"]
                    retry_counts = retry_body.get("failureCounts") or {}
                    all_transient &= sum(int(v) for k, v in retry_counts.items()
                                         if k in TRANSIENT_FAILURE_CODES) == retry_failures
                    retry_symbols = _extract_transient_failed_symbols(retry_body)
            if state is not None:
                state["rawBody"] = body
            return failures == 0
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
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    lock_handle = open(LOCK, "a")
    wait_until = time.monotonic() + 1800
    while True:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= wait_until:
                log("another update run holds the lock after 30 minutes; update failed")
                raise SystemExit(75) from None
            time.sleep(10)
    raise SystemExit(asyncio.run(main()))
