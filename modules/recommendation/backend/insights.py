"""Read-only research views. A vote is one originating strategy, never a run or a version.

Forward cohorts use the first publication (no hindsight substitution); historical queries use the
latest revision. Historical absences refer to the configured roster, not reconstructed activation.
Performance is an observation of price returns, not a simulation of fills or account returns.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from .domain import DomainError, Mode
from .store import Store
from .watch_engine import compute_match_scores

_CN = ZoneInfo("Asia/Shanghai")
_HORIZONS = (1, 5, 10, 20)
_BENCHMARK = "000905.SH"


def _day(value: str | date) -> date:
    if type(value) is date:
        return value
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    except (TypeError, ValueError):
        pass
    raise DomainError(code="invalid_input", message="Use YYYY-MM-DD dates")


def _samples(store, workspace, start, end, market, channel, mode):
    """Only this module's Store. query_history alone drops failed slots and truncates versions.

    Read slot pointers and last attempts in one SELECT; referenced payloads and configs are immutable.
    Never return raw attempt errors, manifest content or other workspace data.
    """
    if channel not in ("watch", "decision") or mode not in tuple(Mode) or not isinstance(market, str) or not market:
        raise DomainError(code="invalid_input", message="Expected a market, watch/decision and valid mode")
    with store._lock:
        rows = store._conn().execute("""
            SELECT b.binding_id, b.activation, r.config_json, d.session_date, d.revision,
                   s.snapshot_id, s.published_at_ms, s.revision_no, a.job_state, a.error_json
              FROM bindings b JOIN binding_revisions r
                ON r.workspace_id=b.workspace_id AND r.binding_id=b.binding_id
              LEFT JOIN day_slots d ON d.workspace_id=r.workspace_id AND d.binding_id=r.binding_id
                AND d.revision=r.revision AND d.market=? AND d.channel=? AND d.mode=?
                AND d.session_date BETWEEN ? AND ?
              LEFT JOIN snapshots s ON s.workspace_id=d.workspace_id AND s.slot_id=d.slot_id
                AND CASE WHEN d.mode='forward' THEN s.revision_no=1 ELSE s.snapshot_id=d.success_snapshot_id END
              LEFT JOIN attempts a ON a.workspace_id=d.workspace_id AND a.slot_id=d.slot_id
                AND a.attempt_no=(SELECT MAX(last.attempt_no) FROM attempts last
                                  WHERE last.workspace_id=d.workspace_id AND last.slot_id=d.slot_id)
             WHERE b.workspace_id=? AND (d.slot_id IS NOT NULL OR r.revision=COALESCE(b.active_revision,b.current_revision))
             ORDER BY b.binding_id, r.revision, d.session_date
        """, (market, channel, mode, start.isoformat(), end.isoformat(), workspace)).fetchall()
    roster, dated = {}, defaultdict(dict)
    for row in rows:
        config = json.loads(row["config_json"])
        if config["market"] != market:
            continue
        family = config["objectId"]
        source = {"familyId": family, "bindingId": row["binding_id"], "activationNow": row["activation"]}
        reason = "no_snapshot" if channel in config["channels"] else "unsupported_channel"
        if family not in roster or reason == "no_snapshot":
            roster[family] = {**source, "reason": reason}
        if not row["session_date"]:
            continue
        day = dated[row["session_date"]]
        # Compare immutable strategy revisions, not today's activation or the scores of the stocks.
        stamp = row["published_at_ms"] or 0
        order = ((-stamp, -row["revision"]) if mode == "forward" else (row["revision"], stamp))
        key = (bool(row["snapshot_id"]), *order, row["binding_id"])
        if family in day and day[family][0] >= key:
            continue
        source.update(bindingRevision=row["revision"], snapshotId=row["snapshot_id"], revisionNo=row["revision_no"])
        if not row["snapshot_id"]:
            err = json.loads(row["error_json"] or "{}") or {}
            source["reason"] = row["job_state"] or reason
            if isinstance(err, dict):
                source["blockingCodes"] = err.get("blockingCodes") or []
        day[family] = key, source
    return roster, dated


def _absent_reason(payload):
    expected = "current" if payload["mode"] == "forward" else "historical"
    if payload["validity"] != expected:
        return payload["validity"]
    if payload["outcome"] not in ("selected", "empty", "decided"):
        return payload["outcome"]
    if payload.get("evidenceStatus", "verified") != "verified" or (
        payload.get("dataQuality") or {}
    ).get("status", "passed") != "passed":
        return "unverified"
    return None


def _targets(payload):
    # A ranking is not a selection. Historical decision targets may only name the instrument ID.
    labels = {r["instrumentId"]: r for r in payload.get("ranking") or []}
    for target in payload.get("targets") or []:
        if target.get("weight") == 0 or target.get("direction") == "short":
            continue
        label = labels.get(target["instrumentId"], {})
        yield {**target, "symbol": target.get("symbol") or label.get("symbol"),
               "name": target.get("name") or label.get("name")}


def _match_priority(query: str, target: dict) -> int | None:
    """Resolve a person's lookup text against one recorded target, most specific match first.

    0: exact internal instrumentId; 1: full symbol (case-insensitive); 2: 6-digit code prefix of the symbol;
    3: exact name (case-insensitive); 4: name substring (case-insensitive).
    """
    q = str(query or "").strip()
    if not q:
        return None
    ql = q.casefold()
    iid = str(target.get("instrumentId") or "").strip()
    symbol = str(target.get("symbol") or "").strip()
    name = str(target.get("name") or "").strip()
    if iid == q:
        return 0
    if symbol and symbol.casefold() == ql:
        return 1
    if len(q) == 6 and q.isdigit() and symbol and symbol.casefold().startswith(ql):
        return 2
    if name and name.casefold() == ql:
        return 3
    if name and ql in name.casefold():
        return 4
    return None


def _resolve_instrument(store, workspace, dated, query: str) -> str | None:
    """Find the recorded instrument a code or name lookup refers to, strictly within the sampled snapshots."""
    q = str(query or "").strip()
    if not q:
        return None
    candidates: dict[str, tuple[int, str, str]] = {}
    for samples in dated.values():
        for source in samples.values():
            snapshot_id = source[1].get("snapshotId")
            if not snapshot_id:
                continue
            payload = store.get_snapshot(workspace, snapshot_id)["payload"]
            if _absent_reason(payload):
                continue
            for target in _targets(payload):
                iid = target.get("instrumentId")
                if not iid:
                    continue
                priority = _match_priority(q, target)
                if priority is None:
                    continue
                rank = (priority, str(target.get("symbol") or ""), iid)
                current = candidates.get(iid)
                if current is None or rank < current:
                    candidates[iid] = rank
    if not candidates:
        return None
    return min(candidates, key=lambda iid: candidates[iid])


def _tally(store, workspace, day, roster, samples, instrument_id=None):
    valid, absent, rows = [], [], {}
    for family in sorted(roster):
        if family not in samples:
            absent.append(roster[family])
            continue
        source = samples[family][1]
        if not source["snapshotId"]:
            absent.append(source)
            continue
        payload = store.get_snapshot(workspace, source["snapshotId"])["payload"]
        reason = _absent_reason(payload)
        if reason:
            absent.append({**source, "reason": reason})
            continue
        source = {**source, "recipeId": payload.get("recipeId"), "recipeVersion": payload.get("recipeVersion"),
                  "strategyName": payload.get("strategyName"),
                  "outcome": payload["outcome"]}
        valid.append(source)
        ranking_rows = list(payload.get("ranking") or [])
        score_map = {}
        if payload.get("channel") == "watch" and ranking_rows:
            computed = compute_match_scores(ranking_rows)
            score_map = {row.get("instrumentId"): score
                         for row, score in zip(ranking_rows, computed, strict=True)
                         if row.get("instrumentId")}
        ranked_count = payload.get("rankedCount")
        if ranked_count is None and ranking_rows:
            ranked_count = len(ranking_rows)
        for target in _targets(payload):
            iid = target["instrumentId"]
            if instrument_id is not None and iid != instrument_id:
                continue
            item = rows.setdefault(iid, {"instrumentId": iid, "symbol": target["symbol"], "name": target["name"],
                                         "sources": [], "votes": 0})
            watch_target = payload.get("channel") == "watch"
            match_score = target.get("matchScore") if watch_target else None
            if watch_target and match_score is None:
                match_score = score_map.get(iid)
            item["sources"].append({**source, "rank": target["rank"], "score": target.get("score"),
                                     "matchScore": match_score,
                                     "rankedCount": ranked_count if watch_target else None,
                                     "channel": payload.get("channel"),
                                     "weight": target.get("weight")})
            item["votes"] += 1
    summary = {"sessionDate": day, "validCount": len(valid), "absent": absent, "familyCount": len(roster)}
    if instrument_id is not None:
        found = rows.get(instrument_id)
        return {**summary, "votes": found["votes"] if found else 0, "sources": found["sources"] if found else [],
                "status": "selected" if found else "not_selected" if valid else "no_sample"}
    return {**summary, "valid": valid, "rows": sorted(rows.values(), key=lambda r: (-r["votes"], r["instrumentId"]))}


def resonance(store: Store, workspace_id: str, *, session_date, market="CN", channel="watch", mode="forward") -> dict:
    """One date, market, channel and mode. Explicit empty lists are valid votes for no names."""
    day = _day(session_date)
    roster, dated = _samples(store, workspace_id, day, day, market, channel, mode)
    return {"market": market, "channel": channel, "mode": mode,
            **_tally(store, workspace_id, day.isoformat(), roster, dated[day.isoformat()])}


def instrument_history(store: Store, workspace_id: str, *, instrument_id: str, date_from, date_to,
                       market="CN", channel="watch", mode="forward") -> dict:
    """Calendar dates, inclusive. No recorded sample is not an exit or proof of a failed trading day."""
    start, end = _day(date_from), _day(date_to)
    if not isinstance(instrument_id, str) or not instrument_id.strip() or not 0 <= (end - start).days < 366:
        raise DomainError(code="invalid_input", message="Expected an instrument ID and 1–366 calendar dates")
    roster, dated = _samples(store, workspace_id, start, end, market, channel, mode)
    # A lookup may be an internal instrumentId, a full symbol (002032.SZ), a 6-digit code (002032), or a name.
    # Resolve it to the recorded instrumentId once, then tally that instrument across the requested calendar days.
    resolved = _resolve_instrument(store, workspace_id, dated, instrument_id) or instrument_id.strip()
    days = []
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        days.append(_tally(store, workspace_id, day, roster, dated[day], resolved))
    return {"market": market, "channel": channel, "mode": mode, "instrumentId": resolved,
            "dateFrom": start.isoformat(), "dateTo": end.isoformat(), "days": days}
