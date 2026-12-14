"""Original-strategy preflight and receipt checks. No submission, private worker, write or forward result.

The generated Quant client can start a *saved object*. It cannot atomically request frozen source +
pre-sealed inputs + no fill + an owner-scoped, recoverable job. Never try a real submission to probe this.
Historical evidence and independent daily rankings have separate gates.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import t

from .domain import BindingConfig, DomainError, request_key


def _require(ok, code: str, field: str) -> None:
    if not ok:
        raise DomainError(code=code, message=t("Missing or inconsistent {field}", field=field), details={"field": field})


def _day(value: str) -> str:
    if isinstance(value, str):
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise DomainError(code="invalid_input", message="Expected an ISO session date")


def continuous_preflight(config: BindingConfig | None = None, *, session_date: str | None = None) -> dict:
    """Static capability verdict for application services, not an up-to-date market check.

    No caller-supplied flags or historical snapshots can authorize forward execution. Revisit on a
    versioned public Quant contract change, *after* no-network, recovery and prefix parity tests.
    """
    reasons = []

    def missing(requirement, message, next_step, evidence, code="capability_missing"):
        reasons.append({"requirement": requirement, "code": code, "message": message,
                        "nextStep": next_step, "evidence": evidence})

    if config is None or config.signal_pins:
        missing("independentRollingVersions", "没有已核验的独立滚动信号和逐项入库、发布收据。",
                "保留原钉版；独立版本须核对配方、精确标签、覆盖、修订和历史差异。",
                "quant.publish_snapshot / quant.read_library_values", "no_verified_rolling_signal_version")
    missing("frozenStrategy", "复制当前对象不能证明复现了历史策略源码、参数、设置及环境。",
            "由 Quant 对获准的冻结版本创建隔离运行，核对指纹，禁止回写原对象。",
            "quant.create_object(fromRun) / quant.read_run(part=\"materials\")")
    missing("sealedInputsOnly", "原生启动不能指定封存清单并强制禁止隐式补采。",
            "需要只消费核验快照的原生入口、行情任务终态、交易日历和收盘覆盖凭据。",
            "quant.start_run(objectId)")
    missing("recoverableSubmission", "无法凭调用方关联键安全认领和核对提交结果不明的任务。",
            "需要按工作区和归属隔离的幂等提交、查回和取消；未知任务不可重提。",
            "quant.start_run / quant.list_runs / quant.manage_run(op=\"cancel\")")
    missing("nativePrefixParity", "尚未证明截断运行末态可作为连续账户状态。",
            "从固定起点、热身及初始资本重放，对照次日长运行前缀的决策、挂单、成交、持仓和资金。",
            "quant.read_run(part=\"materials\") / G03 / G07")
    return {"status": "blocked", "jobState": "blocked", "supported": False, "published": False,
            "submitted": False, "snapshotId": None, "parity": "unverified", "publication": "research_only",
            "channels": ["decision", "simulation"], "sessionDate": _day(session_date) if session_date is not None else None,
            "blockingCodes": list(dict.fromkeys(r["code"] for r in reasons)), "reasons": reasons,
            "requirements": [r["requirement"] for r in reasons]}


@dataclass(frozen=True)
class RollingInput:
    """Internal receipt from an authorized producer, never a user request or a permission to write."""

    parameter: str
    baseline_version: str
    version: str
    policy: str
    label: str
    sim_available_at: str
    recorded_at: str
    published_at: str
    recipe_digest: str
    digest_before: str
    digest_after: str
    coverage_id: str
    revision: str
    auto_update: bool


def _clock(raw: str, field: str) -> int:
    from .watch_engine import parse_iso_ns

    stamp = parse_iso_ns(raw)
    _require(stamp is not None and 0 < stamp < 2**63, "calendar_unknown", field)
    return stamp


def inspect_rolling_inputs(config: BindingConfig, *, inputs: tuple[RollingInput, ...], anchors: dict[str, str],
                           recipes: dict[str, str], session_date: str, close_at: str, next_open: str,
                           observed_at: str, sealed_at: str, visible_at: str, received_at: str | None = None) -> dict:
    """Audit independently pinned signal versions and the next-open window, never publish.

    Inputs MUST come from trusted server-side evidence. Calendar, previous complete month anchors,
    coverage, approved recipe hashes and delivery policy must be verified independently. This check
    alone is NOT proof of the calendar, provider ownership, prefix parity or even that a run exists.
    It cannot override continuous_preflight. Receipt times are distinct from simulated availability.
    """
    day = _day(session_date)
    zone = ZoneInfo(config.timezone)
    close = _clock(close_at, "closeAt")
    deadline = _clock(next_open, "nextOpen")
    observed = _clock(observed_at, "observedAt")
    sealed = _clock(sealed_at, "inputsSealedAt")
    visible = _clock(visible_at, "visibleAt")
    received = _clock(received_at, "receivedAt") if received_at is not None else visible

    def local_day(ns):
        return datetime.fromtimestamp(ns // 1_000_000_000, UTC).astimezone(zone).date().isoformat()

    _require(local_day(close) == day and local_day(deadline) > day, "calendar_unknown", "nextOpen")
    _require(close <= observed <= sealed <= visible <= received, "invalid_timestamp", "observationWindow")
    baseline = {p.parameter: p.version_id for p in config.signal_pins}
    by_parameter = {i.parameter: i for i in inputs}
    _require(len(baseline) == len(config.signal_pins) == len(inputs) and
             by_parameter.keys() == baseline.keys() == anchors.keys() == recipes.keys(),
             "no_verified_rolling_signal_version", "signalPins")
    manifest = []
    for name, item in sorted(by_parameter.items()):
        _require(item.baseline_version == baseline[name] and bool(item.policy) and item.policy == config.rolling_policy
                 and re.fullmatch(r"[0-9a-f]{64}", item.recipe_digest or "") and item.recipe_digest == recipes[name],
                 "source_changed", "frozenPolicy")
        _require(bool(item.version) and item.version not in baseline.values() and item.auto_update is False,
                 "no_verified_rolling_signal_version", "independentVersion")
        _require(bool(item.coverage_id), "coverage_unexplained", "coverageReceipt")
        _require(bool(item.revision) and re.fullmatch(r"[0-9a-f]{64}", item.digest_before or "")
                 and item.digest_before == item.digest_after, "input_revision_changed", "inputDigest")
        sim = _clock(item.sim_available_at, "simAvailableAt")
        recorded = _clock(item.recorded_at, "recordedAt")
        published = _clock(item.published_at, "versionPublishedAt")
        _require(_day(item.label) == anchors[name] and item.label <= local_day(sim) and sim <= close
                 and max(recorded, published) <= sealed, "signal_stale", "signalClocks")
        manifest.append({**asdict(item), "sim_available_at": str(sim), "recorded_at": str(recorded),
                         "published_at": str(published)})
    expired = received >= deadline
    return {"published": False, "sessionDate": day, "inputs": manifest,
            "inputFingerprint": request_key(config.digest(), day, close, deadline, manifest),
            "validity": "expired" if expired else "unverified", "validUntil": next_open,
            "earliestExecutionAt": None if expired else next_open,
            "reasonCodes": ["deadline_missed"] if expired else [],
            "observedAt": observed_at, "inputsSealedAt": sealed_at, "visibleAt": visible_at, "receivedAt": received_at}
