"""A synthetic, fully isolated run fixture shaped like the real #8 evidence — rebuilt for M2-A.2.

M2-A.1's fixture was self-consistent in a way the real run is not: reports sat in the run root, the result index
repeated the returned key names verbatim, frozen signals were stamped one hour *after* the decision they feed, and
signal scores differed from ranking scores. M2-A.2 rebuilds it on the structure facts of the real original (the
authorized read-only pilot facts documented in the M2-A.2 report §2):

* reports live at ``output/python/<unit>/…``, the result index at ``output/result-index.json``, and the index
  declares artifact names *relative to the index's logical directory* (``python/<unit>/report-17.parquet``),
  while ``read_run_materials`` returns run-root keys (``output/python/<unit>/report-17.parquet``);
* the result index carries the real #8 ``Account`` family — ``Account equity``, ``Account performance``,
  ``Account daily returns · <account> · <currency>`` and the account *state* table ``Account · <account>`` — so
  title-prefix matching cannot tell them apart and semantic matching must;
* identity is a real hierarchy: engine-native instrument id → ``info.sources[].instrument.instrumentId`` (a
  different, stable id) → ``invocation.index.members[].instrumentId``; ``info.sources`` is non-empty and display
  symbols are only an auxiliary view;
* the frozen signals follow the native join contract of the pilot: ``ts_init == ranking.ts_available`` (the
  simulated availability clock is the decision section), ``ts_event <= ts_init`` (the label clock is not after
  it), signal ``value`` equals the ranking ``value``, the signal ``version`` is the frozen *integer* version and
  ``versionId`` is a separate string, and the declared publication time of the version is a real-world fact kept
  apart from both simulated clocks — later than the sections, the way the 12-01/12-09 original behaves;
* signal rows are *not* the ranking rows: every ranked instrument has exactly one traceable signal per decision
  section, and the frozen file also carries rows no ranking row consumes (a non-decision day), so row-count
  equality is never the rule — the section × native-identity join is.

Everything is generated inside the caller's temporary directory: no production database, no production copy, no
production path named.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

RUN_ID = "run-2a2synthetic00000000000000000001"
OBJECT_ID = "2a2a0000-0000-4000-8000-000000000001"
OBJECT_NAME = "合成8形状基线（隔离种子）"
SIGNAL_NAME = "合成低波动(月)"
SIGNAL_FIELD = "value"
SIGNAL_VERSION = 1                            # the frozen integer version the signal/decision rows carry
SIGNAL_VERSION_ID = "ver-2a2synthetic0001"    # the versionId string — a different field, never conflated
SIGNAL_PUBLISHED_AT = "2019-06-01T02:00:00.000Z"   # real-world publication evidence: after the sections
SIGNAL_RECORDED_AT = "2019-06-01T02:00:00.000Z"    # actual recording evidence, kept apart from simulated clocks

SECTION_A_NS = 1_547_190_000_000_000_000   # 2019-01-11T07:00Z (15:00+08)
SECTION_B_NS = 1_557_126_000_000_000_000   # 2019-05-06T07:00Z (15:00+08)
SECTIONS_NS = (SECTION_A_NS, SECTION_B_NS)
LABEL_GAP_NS = 30 * 86_400_000_000_000     # ts_event is the label, one month before the simulated availability
EXTRA_SIGNAL_NS = SECTION_B_NS + LABEL_GAP_NS   # a day with no decision: signals exist beyond ranking sections
EXTRA_SIGNAL_SLOTS = (1, 2, 3, 4, 5, 6)

UNIT = "001---2a2---500----Top20---"              # the real run's unit folder shape, never a report number
REPORT_DIR = f"output/python/{UNIT}"              # returned-key form (run-root relative)
INDEX_REFERENCE = "output/result-index.json"
EXCLUSIONS_NAME = "output/data/index-exclusions.parquet"
LEDGER_NAME = "output/strategy/rebalances.parquet"
UNCONSUMED_REFERENCE = "scratch/placeholder.json"  # returned by the contract, consumed by nothing

TARGETS_PER_SECTION = 18        # positive-weight rows per decision section
MEMBERS_AT_DECISION = 20        # frozen members effective at a decision time
MEMBER_INTERVALS = 24           # total historical membership intervals in the frozen invocation
EXCLUDED_AT_DECISION = 2        # members carrying exclusion records between the sections
INVEST_FRACTION = 0.855         # 18 × 0.0475
WEIGHT_EACH = 0.0475
HALTED_SLOT = 4                 # the example: ranked 17th, order rejected, target kept
HALTED_REASON = "No bar: halted or not trading, the position is kept. (synthetic)"
FORMER_SLOT = 23                # a former constituent: inside the frozen universe (display), ranked in no section


def _code(slot: int) -> str:
    return f"6002{slot:02d}.SH"


def _native(slot: int) -> str:
    seed = hashlib.sha256(_code(slot).encode()).hexdigest()[:8]
    return f"{_code(slot).replace('.', '_')}-CN-{seed}.SIM_CNY"


def _stable(slot: int) -> str:
    """The stable instrument id: a *different* string from the engine-native id, as in the real identity chain."""
    return "vi2_" + hashlib.sha256(f"stable-{_code(slot)}".encode()).hexdigest()[:24]


HALTED_CODE = _code(HALTED_SLOT)
HALTED_NATIVE = _native(HALTED_SLOT)
FORMER_CODE = _code(FORMER_SLOT)   # 600223.SH: left the index before the backtest window, still in the universe


def score(slot: int) -> float:
    """The one published score of an instrument; ranking value and frozen signal value are the same number."""
    return round(1.0 / slot, 9)


def rank_of(slot: int) -> int:
    """Ascending score order: slot 20 ranks 1, slot 1 ranks 20 (excluded members carry the tail, zero weight)."""
    return 21 - slot


def ranked_slots() -> list[int]:
    """The ranked universe of a decision section: every member effective then, in ascending score order."""
    return [slot for slot in range(MEMBERS_AT_DECISION, 0, -1)]


def params_digest(params: dict) -> str:
    """The canonical parameter digest, exactly the pilot's rule (sort_keys, no NaN)."""
    return hashlib.sha256(json.dumps(params, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class SyntheticRun:
    root: Path
    run_id: str
    object_id: str
    object_record: dict
    run_record: dict
    expectations: dict

    @property
    def ranking_reference(self) -> str:
        return f"{REPORT_DIR}/report-ranking.parquet"

    @property
    def decisions_reference(self) -> str:
        return f"{REPORT_DIR}/report-rebalances.parquet"


def build_synthetic_run(data_root: Path, *, workspace_id: str = "seed-workspace",
                        positive_targets: int = TARGETS_PER_SECTION, ledger_cash: bool = True) -> SyntheticRun:
    """Create the whole run under ``data_root/runs/<runId>/`` and return its records and golden expectations.

    ``positive_targets`` sizes the strategy's equal-weight top-N (the default 18 mirrors the M2-A fixture; 20
    mirrors the real #8 semantics of 20 × 4.75% + 5% remaining cash), and ``ledger_cash`` decides whether the
    native ledger carries an explicit CASH line at all (M2-B.1: a native ledger does not add one
    unconditionally)."""
    import pyarrow as pa
    import pyarrow.parquet as parquet

    excluded = MEMBERS_AT_DECISION - positive_targets      # ranked-but-not-selected slots carry the explicit zeros
    invested = round(positive_targets * WEIGHT_EACH, 10)
    run_root = data_root / "runs" / RUN_ID
    report_dir = run_root / REPORT_DIR
    report_dir.mkdir(parents=True)
    (run_root / "output" / "data").mkdir(parents=True, exist_ok=True)
    (run_root / "output" / "strategy").mkdir(parents=True, exist_ok=True)
    (run_root / "scratch").mkdir(parents=True, exist_ok=True)
    (run_root / UNCONSUMED_REFERENCE).write_text("{}", encoding="utf-8")  # returned but consumed by nothing

    slots = ranked_slots()  # slots 20..1: ascending score order, ranks 1..20
    display = [{"nativeInstrument": _native(slot), "symbol": _code(slot)} for slot in range(1, MEMBER_INTERVALS + 1)]
    members = []
    for slot in range(1, MEMBER_INTERVALS + 1):
        if slot <= MEMBERS_AT_DECISION:
            effective, until = 1_483_228_800_000, 1_798_761_599_999          # 2017-01-01 → 2027-01-01
        elif slot <= MEMBERS_AT_DECISION + 2:
            effective, until = 1_577_836_800_000, 1_798_761_599_999          # joins 2020-01-01: not yet a member
        else:
            effective, until = 1_483_228_800_000, 1_514_764_799_999          # left 2017-12-31: no longer a member
        members.append({"assetId": _stable(slot), "code": _code(slot), "instrumentId": _stable(slot),
                        "symbol": _code(slot), "effectiveTime": effective, "effectiveUntil": until,
                        "knownAt": 1_451_606_400_000})                        # known since 2016-01-01
    exclusions = [{"assetId": _stable(slot), "instrumentId": _stable(slot), "symbol": _code(slot),
                   "since": 1_549_363_200_000, "until": 1_554_038_399_999, "kind": "missing_price",
                   "reason": "The synthetic source has no prices for this member between the sections"}
                  for slot in range(1, excluded + 1)]

    params = {"top_n": positive_targets, "invest_fraction": invested, "weighting": "equal",
              "signal": SIGNAL_NAME}
    invocation = {"runId": RUN_ID, "title": OBJECT_NAME, "mode": "run", "operation": "strategy.backtest",
                  "entry": "strategy.py",
                  "params": params,
                  "libraryValues": {"items": [{"name": SIGNAL_NAME, "parameter": "signal",
                                               "fields": [SIGNAL_FIELD], "version": SIGNAL_VERSION,
                                               "versionId": SIGNAL_VERSION_ID, "state": "updating",
                                               "publishedAt": SIGNAL_PUBLISHED_AT,
                                               "recordedAt": SIGNAL_RECORDED_AT,
                                               "rows": 46, "instruments": MEMBER_INTERVALS}]},
                  "index": {"selection": {"instrument": {"symbol": "000905.SH"}}, "members": members,
                            "exclusions": exclusions, "intervals": MEMBER_INTERVALS,
                            "instruments": MEMBER_INTERVALS},
                  "display": display,
                  "runSettings": {"capital": 1_000_000, "fill": "nextOpen"}}
    (run_root / "invocation.json").write_text(json.dumps(invocation, ensure_ascii=False), encoding="utf-8")

    info = {"instruments": [{"id": _native(slot), "symbol": _code(slot), "venue": "CN", "marketType": "spot",
                             "rows": 100, "version": 1} for slot in range(1, MEMBER_INTERVALS + 1)],
            "sources": [{"nativeInstrument": _native(slot),
                         "instrument": {"instrumentId": _stable(slot), "symbol": _code(slot),
                                        "displaySymbol": _code(slot), "name": f"合成标的{_code(slot)}",
                                        "venueId": "CN", "assetClass": "equity", "currency": "CNY"}}
                        for slot in range(1, MEMBER_INTERVALS + 1)],
            "index": {}}
    (run_root / "info.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")

    # frozen signals: one row per member per decision section on the native join clock, plus rows on a day with
    # no decision at all — the frozen file is *not* a copy of the ranking (46 ≠ 40 rows)
    signal_rows = [{"name": SIGNAL_NAME, "instrument": _native(slot), "field": SIGNAL_FIELD,
                    "value": score(slot), "version": SIGNAL_VERSION,
                    "ts_event": section - LABEL_GAP_NS, "ts_init": section}
                   for section in SECTIONS_NS for slot in range(1, MEMBERS_AT_DECISION + 1)]
    signal_rows += [{"name": SIGNAL_NAME, "instrument": _native(slot), "field": SIGNAL_FIELD,
                     "value": score(slot), "version": SIGNAL_VERSION,
                     "ts_event": EXTRA_SIGNAL_NS - LABEL_GAP_NS, "ts_init": EXTRA_SIGNAL_NS}
                    for slot in EXTRA_SIGNAL_SLOTS]
    parquet.write_table(pa.table({key: [row[key] for row in signal_rows] for key in
                                  ("name", "instrument", "field", "value", "version", "ts_event", "ts_init")}),
                        run_root / "library-values.parquet")

    # ── decision and execution reports, at the real output/python/<unit>/ location ───────────────────────────────
    ranking_rows = []
    for section in SECTIONS_NS:
        for slot in slots:  # ascending score: rank 1..20
            ranking_rows.append({"index": len(ranking_rows), "ts_available": str(section),
                                 "instrument": _native(slot), "rank": rank_of(slot), "value": score(slot),
                                 "weight": WEIGHT_EACH if slot > excluded else 0.0})
    parquet.write_table(pa.table({key: [row[key] for row in ranking_rows] for key in
                                  ("index", "ts_available", "instrument", "rank", "value", "weight")}),
                        report_dir / "report-ranking.parquet")

    decision_rows = [{"index": index, "ts_available": str(section), "state": "rebalanced",
                      "reason": "monthly rebalance", "version": SIGNAL_VERSION}
                     for index, section in enumerate(SECTIONS_NS)]
    parquet.write_table(pa.table({key: [row[key] for row in decision_rows] for key in
                                  ("index", "ts_available", "state", "reason", "version")}),
                        report_dir / "report-rebalances.parquet")

    # The raw "Orders" report models the native engine's own table (``order.to_dict()``), whose side column is
    # the engine's raw ``BUY``/``SELL`` — a different layer from the strategy ledger's mapped ``Buy``/``Sell``
    # below. The consumer matches this report by title, columns and row count only; it never reads the values.
    def orders_rows(section_ns: int) -> list[dict]:
        rows = [{"client_order_id": f"o-{section_ns}-1", "instrument_id": _native(20), "side": "BUY",
                 "quantity": 100.0, "status": "Filled", "ts_init": str(section_ns + 1)},
                {"client_order_id": f"o-{section_ns}-2", "instrument_id": _native(19), "side": "BUY",
                 "quantity": 100.0, "status": "Filled", "ts_init": str(section_ns + 2)}]
        if section_ns == SECTION_B_NS:
            rows.append({"client_order_id": f"o-{section_ns}-3", "instrument_id": HALTED_NATIVE, "side": "BUY",
                         "quantity": 100.0, "status": "Rejected", "ts_init": str(section_ns + 3)})
        return rows

    orders = [row for section in SECTIONS_NS for row in orders_rows(section)]
    parquet.write_table(pa.table({key: [row[key] for row in orders] for key in
                                  ("client_order_id", "instrument_id", "side", "quantity", "status", "ts_init")}),
                        report_dir / "report-orders.parquet")
    fills = [{"instrument_id": row["instrument_id"], "status": row["status"], "filled_qty": 100.0,
              "ts_init": row["ts_init"]} for row in orders if row["status"] == "Filled"]
    parquet.write_table(pa.table({key: [row[key] for row in fills] for key in
                                  ("instrument_id", "status", "filled_qty", "ts_init")}),
                        report_dir / "report-order-fills.parquet")
    trade_fills = [{"trade_id": f"t-{index}", "last_qty": 100.0, "last_px": 10.0,
                    "ts_event": row["ts_init"]} for index, row in enumerate(fills)]
    parquet.write_table(pa.table({key: [row[key] for row in trade_fills] for key in
                                  ("trade_id", "last_qty", "last_px", "ts_event")}),
                        report_dir / "report-fills.parquet")
    positions = [{"position_id": f"p-{index}", "quantity": 100.0, "ts_opened": SECTION_A_NS + 1}
                 for index in range(2)]
    parquet.write_table(pa.table({key: [row[key] for row in positions] for key in
                                  ("position_id", "quantity", "ts_opened")}),
                        report_dir / "report-positions.parquet")
    events = [{"event_id": f"e-{index}", "ts_event": row["ts_init"]} for index, row in enumerate(orders)]
    parquet.write_table(pa.table({key: [row[key] for row in events] for key in ("event_id", "ts_event")}),
                        report_dir / "report-order-events.parquet")

    # ── the Account family of the real index: three sibling reports that share the "Account" prefix ──────────────
    account_id = "SIM_DEMO-001"
    equity_rows = [{"index": index, "account": account_id, "currency": "CNY", "timestampNs": str(section + 1),
                    "equity": 1_000_000.0, "drawdown": 0.0}
                   for index, section in enumerate(SECTIONS_NS)]
    parquet.write_table(pa.table({key: [row[key] for row in equity_rows] for key in
                                  ("index", "account", "currency", "timestampNs", "equity", "drawdown")}),
                        report_dir / "report-account-equity.parquet")
    performance = [{"account": account_id, "currency": "CNY", "initialEquity": 1_000_000.0,
                    "finalEquity": 1_000_000.0, "totalReturn": 0.0, "maximumDrawdown": 0.0}]
    parquet.write_table(pa.table({key: [row[key] for row in performance] for key in
                                  ("account", "currency", "initialEquity", "finalEquity", "totalReturn",
                                   "maximumDrawdown")}),
                        report_dir / "report-account-performance.parquet")
    daily_returns = [{"index": index, "timestampNs": str(section + 1), "return": 0.0, "account": account_id,
                      "currency": "CNY"} for index, section in enumerate(SECTIONS_NS)]
    parquet.write_table(pa.table({key: [row[key] for row in daily_returns] for key in
                                  ("index", "timestampNs", "return", "account", "currency")}),
                        report_dir / "report-account-daily-returns.parquet")
    account_state = [{"index": 0, "total": 1_000_000.0, "locked": 0.0, "free": 1_000_000.0, "currency": "CNY",
                      "account_id": account_id, "account_type": "MARGIN"}]
    parquet.write_table(pa.table({key: [row[key] for row in account_state] for key in
                                  ("index", "total", "locked", "free", "currency", "account_id", "account_type")}),
                        report_dir / "report-account.parquet")

    parquet.write_table(pa.table({key: [row[key] for row in exclusions] for key in
                                  ("assetId", "instrumentId", "symbol", "since", "until", "kind", "reason")}),
                        run_root / EXCLUSIONS_NAME)

    # the strategy ledger: the execution-side fact, kept separate from the pre-match target — written in the
    # native Quant ledger's own contract and units (M2-B.2): each order carries the producer's full field set
    # (name/side/qty/filled/price/status/reason; ``qty`` is the ordered quantity and ``price`` is None for an
    # order that never traded), ``side`` is the producer's own ``Buy``/``Sell`` mapping, ``actual`` holds
    # post-order position *weights* (quantity × price / equity, written for every target symbol with 0.0 when
    # nothing is held), ``count`` is the order count, and ``skipped`` is None outside a skipped section. The
    # consumer verifies these separately and never rebuilds them from orders, fills or positions.
    #
    # The native producer seeds *every* tradable instrument of the frozen universe at an explicit 0.0 before the
    # chosen names receive their weights (modules/quant/native/strategy_presets.py, ``rebalance``), so the ledger's
    # zero set is the frozen universe minus the positives — wider than the ranking's zero rows whenever a universe
    # instrument had no signal value in that section. The former constituent (slot 23: in ``invocation.display``,
    # ranked nowhere) models exactly that gap: the real #8 handover records 439–479 ranked zeros against
    # 953–1,106 ledger zeros per section.
    actual_positions = {_code(slot): 0.0 for slot in slots}
    actual_positions[FORMER_CODE] = 0.0
    actual_positions[_code(20)] = actual_positions[_code(19)] = round(100.0 * 10.0 / 1_000_000, 6)
    ledger_rows = []
    for section in SECTIONS_NS:
        moment_ms = section // 1_000_000
        targets = {_code(slot): WEIGHT_EACH for slot in slots if slot > excluded}
        targets.update({_code(slot): 0.0 for slot in slots if slot <= excluded})
        targets[FORMER_CODE] = 0.0
        if ledger_cash:
            targets["CASH"] = round(1.0 - invested, 10)
        ledger_orders = [{"name": _code(20), "side": "Buy", "qty": 100.0, "filled": 100.0, "price": 10.0,
                          "status": "Filled", "reason": None},
                         {"name": _code(19), "side": "Buy", "qty": 100.0, "filled": 100.0, "price": 10.0,
                          "status": "Filled", "reason": None}]
        unfilled: list[dict] = []
        if section == SECTION_B_NS:
            ledger_orders.append({"name": HALTED_CODE, "side": "Buy", "qty": 100.0, "filled": 0.0,
                                  "price": None, "status": "Rejected", "reason": HALTED_REASON})
            unfilled = [{"name": HALTED_CODE, "reason": HALTED_REASON}]
        ledger_rows.append({"at": moment_ms, "targets": json.dumps(targets),
                            "ranks": json.dumps({}), "values": json.dumps({}),
                            "actual": json.dumps(actual_positions),
                            "orders": json.dumps(ledger_orders), "count": len(ledger_orders),
                            "unfilled": json.dumps(unfilled), "skipped": None})
    parquet.write_table(pa.table({key: [row[key] for row in ledger_rows] for key in
                                  ("at", "targets", "ranks", "values", "actual", "orders", "count", "unfilled",
                                   "skipped")}),
                        run_root / LEDGER_NAME)

    # ── the run's own result index: artifact names relative to the index's logical directory (output/) ───────────
    artifacts = []

    def artifact(name: str, title: str) -> dict:
        reader = parquet.ParquetFile(run_root / "output" / name)   # index names are output-relative
        return {"name": name, "title": title, "kind": "table", "rows": int(reader.metadata.num_rows),
                "columns": [column.name for column in reader.schema_arrow]}

    artifacts.append(artifact(f"python/{UNIT}/report-ranking.parquet", "Signal ranking"))
    artifacts.append(artifact(f"python/{UNIT}/report-rebalances.parquet", "Signal rebalances"))
    artifacts.append(artifact(f"python/{UNIT}/report-orders.parquet", "Orders"))
    artifacts.append(artifact(f"python/{UNIT}/report-order-fills.parquet", "Order fills"))
    artifacts.append(artifact(f"python/{UNIT}/report-fills.parquet", "Fills"))
    artifacts.append(artifact(f"python/{UNIT}/report-positions.parquet", "Positions"))
    artifacts.append(artifact(f"python/{UNIT}/report-account.parquet", "Account · SIM_DEMO"))
    artifacts.append(artifact(f"python/{UNIT}/report-account-equity.parquet", "Account equity"))
    artifacts.append(artifact(f"python/{UNIT}/report-account-performance.parquet", "Account performance"))
    artifacts.append(artifact(f"python/{UNIT}/report-account-daily-returns.parquet",
                              "Account daily returns · SIM_DEMO-001 · CNY"))
    artifacts.append(artifact(f"python/{UNIT}/report-order-events.parquet", "Order events"))
    artifacts.append(artifact("data/index-exclusions.parquet", "Excluded historical index members and periods"))

    index = {"runId": RUN_ID, "operation": "strategy.backtest", "status": "completed",
             "parameters": params,
             "engineVersion": "synthetic-2a2", "artifacts": artifacts}
    (run_root / INDEX_REFERENCE).write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    created = int(datetime(2026, 12, 10, tzinfo=UTC).timestamp() * 1000)
    object_record = {"id": OBJECT_ID, "kind": "strategy", "name": OBJECT_NAME, "createdAt": created,
                     "updatedAt": created, "workspaceId": workspace_id, "deleted": False,
                     "settings": {"inputs": {}}}
    run_record = {"id": RUN_ID, "objectId": OBJECT_ID, "name": OBJECT_NAME, "objectKind": "strategy",
                  "state": "completed", "number": 1, "runKind": "run", "createdAt": created,
                  "updatedAt": created, "workspaceId": workspace_id, "deleted": False,
                  "data": {"until": 1_796_659_199_999}, "settings": {"account": {}, "data": {}}, "metrics": {}}
    expectations = {
        "name": "synthetic-smoke", "runId": RUN_ID, "state": "completed", "operation": "strategy.backtest",
        "decisions": len(SECTIONS_NS), "decisionState": "rebalanced", "decisionVersion": SIGNAL_VERSION,
        "signalName": SIGNAL_NAME, "signalField": SIGNAL_FIELD, "signalVersion": SIGNAL_VERSION,
        "signalVersionId": SIGNAL_VERSION_ID, "paramsDigest": params_digest(params),
        "rankingRows": len(ranking_rows), "rankingSections": len(SECTIONS_NS),
        "rankingDirection": "ascending",
        "perSectionTargets": positive_targets, "weightEach": WEIGHT_EACH,
        "investFraction": invested,
        "firstDecision": "2019-01-11T07:00", "lastDecision": "2019-05-06T07:00",
        "signalsRows": len(signal_rows), "instruments": MEMBER_INTERVALS,
        "memberIntervals": MEMBER_INTERVALS, "membersAtExample": MEMBERS_AT_DECISION,
        "rankedAtExample": len(ranking_rows) // len(SECTIONS_NS), "exclusionsRows": excluded,
        "exampleDecision": "2019-05-06T07:00", "exampleSymbol": HALTED_CODE,
        "exampleRank": rank_of(HALTED_SLOT),
        "exampleWeight": WEIGHT_EACH, "exampleOrders": 3, "exampleFilled": 2, "exampleRejected": 1,
    }
    return SyntheticRun(root=run_root, run_id=RUN_ID, object_id=OBJECT_ID, object_record=object_record,
                        run_record=run_record, expectations=expectations)


def materials_response(fixture: SyntheticRun, *, references: set[str] | None = None,
                       state: str = "completed") -> dict:
    """The normalized materials shape the consumer works on: paths are exactly the returned references,
    keyed run-root relative like the real contract. ``references`` narrows the returned set (a missing key means
    the contract did not return it — the file may still sit on disk, which is irrelevant by the rule this fixture
    exists to prove)."""
    paths: dict[str, str] = {}
    for path in sorted(fixture.root.rglob("*")):
        if path.is_file() and path.suffix in (".parquet", ".json") and \
                (references is None or path.relative_to(fixture.root).as_posix() in references):
            paths[path.relative_to(fixture.root).as_posix()] = str(path)
    return {"kind": "strategy", "object": OBJECT_NAME, "runId": RUN_ID, "number": 1, "state": state,
            "settings": {}, "metrics": {}, "dataTo": "2026-12-07", "failure": None, "paths": paths, "data": None}


def materials_manifest_v035(fixture: SyntheticRun, *, references: set[str] | None = None,
                            state: str = "completed") -> dict:
    """The Quant v0.3.5 ``quant.read_run(part="materials")`` envelope shape: ``files:[{name,path,bytes}]``,
    ``objectKind``, ``objectId``, ``workspaceId``, ``effectiveSettings``, ``runDirectory``, etc."""
    files: list[dict] = []
    for path in sorted(fixture.root.rglob("*")):
        if path.is_file() and (references is None or path.relative_to(fixture.root).as_posix() in references):
            files.append({
                "name": path.relative_to(fixture.root).as_posix(),
                "path": str(path),
                "bytes": path.stat().st_size,
            })
    return {
        "runId": fixture.run_id,
        "part": "materials",
        "data": {
            "runId": fixture.run_id,
            "objectId": fixture.object_id,
            "objectKind": "strategy",
            "runKind": fixture.run_record.get("runKind", "single"),
            "state": state,
            "workspaceId": fixture.run_record["workspaceId"],
            "effectiveSettings": fixture.run_record.get("settings") or {},
            "freezeId": None,
            "barsPath": None,
            "infoPath": None,
            "freezeMeta": None,
            "runDirectory": str(fixture.root),
            "files": files,
        },
    }
