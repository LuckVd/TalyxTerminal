"""M2-A.2 evidence-consumption tests: the reference-driven consumer over the real #8 evidence shape.

Every M2-A.2 defect the independent reviewer demonstrated gets its own regression, written before the fix:

* problem A — real reference keys: the result index names artifacts relative to its own logical directory while
  the contract returns run-root keys; unsafe names, ambiguity and missing references are refused even when the
  neighbouring file sits on disk;
* problem B — the ``Account`` family: equity/performance/daily-returns must never be selected for the account
  *state* role, multi-account ambiguity must not default to the first;
* problem C — identity/completion: state flips, run-id swaps, skipped events, wrong signal versions, changed
  scores, unknown symbols and files lost after being returned must all answer as structured rejections;
* problem D — the signal join: the fixture itself now follows the native clock contract, and each error shape
  (future signal, wrong score, wrong version, duplicate signal, missing signal, NaN, Inf, duplicate rank) has a
  dedicated negative;
* problem E — per-section constituents across *every* accepted decision section, through the real identity chain.

The fixture is fully synthetic (``recommendation_evidence_fixture``): nothing here touches production data. The
M2-A.1 counter-examples A–J are kept (adapted to the rebuilt fixture) and stay refusals.
"""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager

import pyarrow as pa
import pyarrow.parquet as parquet
import pytest

from modules.recommendation.backend.providers import evidence
from modules.recommendation.backend.providers.evidence import (
    PILOT8,
    GoldenExpectations,
    apply_limitations,
    consume_materials,
    expectations_of,
)
from tests.unit.recommendation_evidence_fixture import (
    FORMER_CODE,
    LABEL_GAP_NS,
    REPORT_DIR,
    SECTION_A_NS,
    SECTION_B_NS,
    SIGNAL_FIELD,
    SIGNAL_NAME,
    SIGNAL_PUBLISHED_AT,
    SIGNAL_VERSION,
    SIGNAL_VERSION_ID,
    UNCONSUMED_REFERENCE,
    WEIGHT_EACH,
    _code,
    _native,
    build_synthetic_run,
    materials_response,
    score,
)

UNKNOWN_NATIVE = "999999_XX-CN-00000000.SIM_CNY"


@pytest.fixture()
def run(tmp_path):
    return build_synthetic_run(tmp_path / "quant")


@pytest.fixture()
def expectations(run):
    return GoldenExpectations.from_dict(run.expectations)


@pytest.fixture()
def materials(run):
    return materials_response(run)


def statuses(report: dict) -> dict:
    return {entry["check"]: entry for entry in report["checks"]}


def failures(report: dict) -> list[dict]:
    return [entry for entry in report["checks"] if entry["status"] == "failed"]


def unfinished(report: dict) -> list[dict]:
    return [entry for entry in report["checks"] if entry["status"] == "not_run"]


def code_of(report: dict, check: str) -> str:
    entry = statuses(report)[check]
    assert entry["status"] == "failed", entry
    return entry["code"]


def narrowed(materials: dict, without: set[str]) -> dict:
    """A materials response whose contract returned fewer references (the files stay on disk — irrelevant)."""
    remaining = set(materials["paths"]) - without
    return {**materials, "paths": {name: path for name, path in materials["paths"].items() if name in remaining}}


@contextmanager
def opened_files():
    """Every file Python-level code opens while the block runs (the audit hook cannot be removed, so it lives for
    the rest of the test process — harmless, it only records)."""
    opened: list[str] = []

    def hook(event, args):
        if event == "open":
            opened.append(str(args[0]))

    sys.addaudithook(hook)
    yield opened


def rewrite_table(fixture, relative: str, *, drop: int = 0, edit=None, extra=None) -> None:
    """Rewrite one fixture table in place — same path, so only the *content* changes."""
    path = fixture.root / relative
    table = parquet.read_table(path)
    if edit is not None:
        table = edit(table)
    if drop:
        table = table.slice(0, table.num_rows - drop)
    if extra is not None:
        table = pa.concat_tables([table, extra])
    parquet.write_table(table, path)


def edit_document(fixture, relative: str, mutate) -> None:
    path = fixture.root / relative
    document = json.loads(path.read_text(encoding="utf-8"))
    mutate(document)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def column_values(table, name: str) -> list:
    return table.column(name).to_pylist()


def set_column(table, name: str, values: list):
    return table.set_column(table.schema.get_field_index(name), name, pa.array(values))


# ── the positive case: a fully returned reference set verifies, from the references alone ───────────────────────────


def test_the_synthetic_baseline_verifies_from_the_returned_references_alone(run, expectations, materials):
    report = consume_materials(materials, expectations)
    assert failures(report) == []
    assert unfinished(report) == []
    assert report["verdict"] == "degraded"  # capped: workspace ownership of this run is not proven here
    assert report["authorization"]["workspaceOwnership"]["verified"] is False
    assert report["authorization"]["workspaceOwnership"]["code"] == "source_workspace_unproven"
    assert report["authorization"]["useAuthorization"]["code"] == "use_authorization_not_claimed"
    assert report["limitations"][0]["code"] == "source_workspace_unproven"
    gold = report["gold"]
    assert gold["decisions"] == 2 and gold["acceptedEvents"] == 2 and gold["skippedEvents"] == 0
    assert gold["rankingRows"] == 40 and gold["positiveTargets"] == 36 and gold["rankingSections"] == 2
    assert gold["firstDecision"].startswith("2019-01-11T07:00")
    assert gold["lastDecision"].startswith("2019-05-06T07:00")
    assert gold["membersAtExample"] == 20 and gold["rankedAtExample"] == 20
    assert gold["signalsRows"] == 46 and gold["signalLinkedRows"] == 40
    assert gold["instruments"] == 24 and gold["memberIntervals"] == 24 and gold["exclusionsInline"] == 2
    assert gold["exampleOrders"] == 3
    assert [stat["members"] for stat in gold["constituentSections"]] == [20, 20]
    assert [stat["ranked"] for stat in gold["constituentSections"]] == [20, 20]

    returned = set(materials["paths"])
    consumed = set(report["consumedReferences"])
    assert consumed <= returned                       # only returned references were consumed
    assert any(name.startswith("output/python/") for name in consumed)   # real report keys
    assert UNCONSUMED_REFERENCE in returned           # a returned but unconsumed file stays unconsumed
    assert UNCONSUMED_REFERENCE not in consumed
    assert set(report["digests"]) == consumed         # every consumed file carries its content digest
    assert str(run.root) not in json.dumps(report)    # no absolute path leaks into the answer
    assert {entry["phase"] for entry in report["checks"]} == {"structure", "content"}
    assert report["phases"]["structure"]["failed"] == 0 and report["phases"]["content"]["failed"] == 0
    assert report["phases"]["content"]["passed"] >= 15   # the content phase is populated, not empty
    assert all(entry["phase"] == "content" for entry in report["checks"]
               if entry["check"] in {"decisions_structure", "signal_linkage", "ranked_within_constituents",
                                     "targets_structure", "ledger_sections", "signal_pin", "params_digest"})


def test_registered_expectations_are_resolved_and_validated():
    assert expectations_of("pilot8-csi500-lowvol-monthly") is PILOT8
    assert PILOT8.ranking_rows == 47_319 and PILOT8.members_at_example == 500
    assert PILOT8.decision_version == 1 and PILOT8.signal_version == 1          # the frozen integer version
    assert PILOT8.signal_version_id == "ver-5165bcf4042e"                        # the versionId string, distinct
    assert PILOT8.signal_name == "中证500低波动(月)" and PILOT8.signal_field == "value"
    assert len(PILOT8.params_digest) == 64 and all(c in "0123456789abcdef" for c in PILOT8.params_digest)
    assert expectations_of(None) is None
    with pytest.raises(ValueError):
        expectations_of("no-such-set")
    with pytest.raises(ValueError):
        GoldenExpectations.from_dict({"rankingRows": 1, "bogus": 2})
    inline = GoldenExpectations.from_dict({"runId": "r", "signalVersionId": "ver-x", "paramsDigest": "d"})
    assert inline.signal_version_id == "ver-x" and inline.params_digest == "d"


# ── problem A: real reference keys vs result-index relative names ────────────────────────────────────────────────────


def test_A_fixture_carries_the_real_logical_layout(run):
    """The fixture must mirror the original: reports under output/python/<unit>/…, index names relative to the
    index's logical directory, contract keys run-root relative."""
    index = json.loads((run.root / "output/result-index.json").read_text(encoding="utf-8"))
    names = {entry["name"] for entry in index["artifacts"]}
    assert "python/001---2a2---500----Top20---/report-ranking.parquet" in names
    assert "data/index-exclusions.parquet" in names
    assert (run.root / REPORT_DIR / "report-ranking.parquet").is_file()
    materials = materials_response(run)
    assert f"{REPORT_DIR}/report-ranking.parquet" in materials["paths"]
    assert "output/result-index.json" in materials["paths"]


def test_A_a_direct_key_form_resolves_without_ambiguity(run, expectations, materials):
    """A producer that returns keys already equal to the index names must also verify — the second candidate
    simply misses."""
    direct = {name[len("output/"):]: path for name, path in materials["paths"].items()
              if name.startswith("output/python/") or name.startswith("output/data/")}
    direct.update({name: path for name, path in materials["paths"].items()
                   if not name.startswith("output/python/") and not name.startswith("output/data/")})
    report = consume_materials({**materials, "paths": direct}, expectations)
    assert failures(report) == []
    assert "output/result-index.json" in report["consumedReferences"]


def test_A_two_candidates_hitting_different_files_are_refused(run, expectations, materials):
    """If the direct name and the index-relative name both exist but point at different files, resolution must
    refuse the ambiguity instead of silently choosing one."""
    paths = dict(materials["paths"])
    index_name = "python/001---2a2---500----Top20---/report-ranking.parquet"
    paths[index_name] = paths[f"{REPORT_DIR}/report-rebalances.parquet"]  # same key shape, different content
    report = consume_materials({**materials, "paths": paths}, expectations)
    assert code_of(report, "report:ranking") == "reference_ambiguous"
    assert report["verdict"] == "rejected"


@pytest.mark.parametrize("bad", ["/etc/passwd", "../library-values.parquet", "python/..\\report.parquet",
                                 "C:report.parquet", "./python/x.parquet"])
def test_A_unsafe_index_names_are_refused(run, expectations, bad):
    edit_document(run, "output/result-index.json",
                  lambda index: index["artifacts"][0].__setitem__("name", bad))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:ranking") == "reference_unsafe"
    assert report["verdict"] == "rejected"


def test_A_a_missing_reference_rejects_even_when_the_file_sits_on_disk(run, expectations, materials):
    ranking = f"{REPORT_DIR}/report-ranking.parquet"
    assert (run.root / ranking).is_file()          # the file is right there in the run directory
    report = consume_materials(narrowed(materials, {ranking}), expectations)
    assert code_of(report, "report:ranking") == "reference_missing"
    assert report["verdict"] == "rejected"
    assert ranking not in report["consumedReferences"]


def test_A_an_index_name_pointing_at_an_unrelated_returned_file_is_refused(run, expectations):
    edit_document(run, "output/result-index.json",
                  lambda index: index["artifacts"][0].__setitem__("name", UNCONSUMED_REFERENCE))
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["report:ranking"]
    assert entry["status"] == "failed"
    assert entry["code"] in {"index_row_mismatch", "index_columns_mismatch", "report_columns_mismatch",
                             "reference_unreadable"}
    assert report["verdict"] == "rejected"


def test_A_unsafe_returned_keys_never_enter_the_reference_set(expectations, run, materials):
    paths = dict(materials["paths"])
    paths["/absolute/escape.parquet"] = str(run.root / "invocation.json")
    paths["../outside.parquet"] = str(run.root / "info.json")
    report = consume_materials({**materials, "paths": paths}, expectations)
    assert code_of(report, "references_shape") == "reference_unsafe"
    assert report["verdict"] == "rejected"
    assert "/absolute/escape.parquet" not in report["consumedReferences"]


# ── problem B: the Account family ────────────────────────────────────────────────────────────────────────────────────


def test_B_the_account_state_report_is_identified_by_semantics(run, expectations, materials):
    report = consume_materials(materials, expectations)
    assert statuses(report)["report:account"]["status"] == "passed"
    assert f"{REPORT_DIR}/report-account.parquet" in report["consumedReferences"]
    for sibling in ("report-account-equity.parquet", "report-account-performance.parquet",
                    "report-account-daily-returns.parquet"):
        assert f"{REPORT_DIR}/{sibling}" not in report["consumedReferences"]
    # the sibling reports are still verified in their own right
    assert statuses(report)["report:order_fills"]["status"] == "passed"
    assert statuses(report)["report:fills"]["status"] == "passed"
    assert statuses(report)["report:orders"]["status"] == "passed"
    assert statuses(report)["report:positions"]["status"] == "passed"
    assert statuses(report)["report:order_events"]["status"] == "passed"


def test_B_account_siblings_are_never_selected_for_the_state_role(run, expectations):
    """Without the explicit ``Account · <account>`` title, the bare ``Account`` role has no supported match at
    all — M2-A.3 problem 9 removed the bare-prefix fallback, so the siblings can no longer be pulled in through
    any prefix form (they were refused as ambiguous before; now there is simply no exact or qualified hit)."""
    edit_document(run, "output/result-index.json",
                  lambda index: index.__setitem__(
                      "artifacts", [entry for entry in index["artifacts"]
                                    if not entry["title"].startswith("Account · ")]))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:account") == "report_missing"
    assert report["verdict"] == "rejected"


def test_B_multi_account_titles_are_refused_not_defaulted(run, expectations, materials):
    import shutil
    second = run.root / REPORT_DIR / "report-account-second.parquet"
    shutil.copy(run.root / REPORT_DIR / "report-account.parquet", second)
    reader = parquet.ParquetFile(second)
    rows = reader.read().to_pylist()
    rows[0]["account_id"] = "SIM_DEMO-002"
    parquet.write_table(pa.Table.from_pylist(rows, schema=reader.schema_arrow), second)
    edit_document(run, "output/result-index.json", lambda index: index["artifacts"].append(
        {"name": "python/001---2a2---500----Top20---/report-account-second.parquet",
         "title": "Account · SIM_DEMO-002", "kind": "table", "rows": 1,
         "columns": [column.name for column in parquet.ParquetFile(second).schema_arrow]}))
    report = consume_materials(materials, expectations)
    assert code_of(report, "report:account") == "report_multi_account_unsupported"
    assert report["verdict"] == "rejected"


# ── problem C: evidence identity and completion state ────────────────────────────────────────────────────────────────


def test_C_materials_state_changed_to_failed_is_rejected(run, expectations):
    report = consume_materials(materials_response(run, state="failed"), expectations)
    assert code_of(report, "run_state") == "run_state_mismatch"
    assert report["verdict"] == "rejected"


def test_C_index_status_or_operation_changed_is_rejected(run, expectations):
    edit_document(run, "output/result-index.json", lambda index: index.__setitem__("status", "failed"))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "index_status") == "index_status_mismatch"
    assert report["verdict"] == "rejected"

    edit_document(run, "output/result-index.json",
                  lambda index: index.__setitem__("operation", "model.backtest"))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "run_operation") == "run_operation_mismatch"


def test_C_invocation_run_id_mismatch_is_rejected(run, expectations):
    edit_document(run, "invocation.json", lambda invocation: invocation.__setitem__("runId", "run-other"))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "invocation_identity") == "run_identity_mismatch"
    assert report["verdict"] == "rejected"


def test_C_a_request_run_id_that_differs_from_the_response_is_rejected(run, expectations, materials):
    report = consume_materials(materials, expectations, request_run_id="run-someone-else")
    assert code_of(report, "run_identity") == "run_identity_mismatch"
    assert report["verdict"] == "rejected"


def test_C_a_rebalanced_event_flipped_to_skipped_is_rejected(run, expectations):
    def flip(table):
        states = column_values(table, "state")
        states[0] = "skipped"
        return set_column(table, "state", states)
    rewrite_table(run, f"{REPORT_DIR}/report-rebalances.parquet", edit=flip)
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["decisions_structure"]
    assert entry["status"] == "failed"
    assert entry["accepted"] == 1 and entry["skipped"] == 1
    assert code_of(report, "decisions_ranking_agree") == "decisions_ranking_mismatch"
    assert code_of(report, "ledger_sections") == "ledger_section_for_skipped"
    assert report["gold"]["acceptedEvents"] == 1 and report["gold"]["skippedEvents"] == 1
    assert report["verdict"] == "rejected"


def test_C_an_unknown_decision_state_is_rejected(run, expectations):
    def flip(table):
        states = column_values(table, "state")
        states[0] = "resumed"
        return set_column(table, "state", states)
    rewrite_table(run, f"{REPORT_DIR}/report-rebalances.parquet", edit=flip)
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["decisions_structure"]
    assert entry["status"] == "failed" and entry["unknownStates"] == ["resumed"]


def test_C_wrong_signal_version_on_a_row_is_rejected(run, expectations):
    def bump(table):
        versions = column_values(table, "version")
        versions[3] = 2
        return set_column(table, "version", versions)
    rewrite_table(run, "library-values.parquet", edit=bump)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "signal_linkage") == "signal_version_mismatch"
    assert report["verdict"] == "rejected"


def test_C_signal_pin_mismatch_is_rejected(run, expectations):
    edit_document(run, "invocation.json",
                  lambda invocation: invocation["libraryValues"]["items"][0].__setitem__(
                      "versionId", "ver-someone-else"))
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["signal_pin"]
    assert entry["status"] == "failed"
    assert entry["expectedVersionId"] == SIGNAL_VERSION_ID and entry["versionId"] == "ver-someone-else"
    assert report["verdict"] == "rejected"

    edit_document(run, "invocation.json",
                  lambda invocation: invocation["libraryValues"]["items"][0].__setitem__("version", 7))
    report = consume_materials(materials_response(run), expectations)
    assert statuses(report)["signal_pin"]["status"] == "failed"


def test_C_integer_version_and_version_id_string_are_not_conflated(run, expectations):
    """The frozen integer version and the ``ver-…`` string are different fields; putting the string where the
    integer belongs (or vice versa) must fail the corresponding check."""
    def swap(table):
        versions = [SIGNAL_VERSION_ID] * table.num_rows   # the versionId string in the integer version column
        return set_column(table, "version", versions)
    rewrite_table(run, "library-values.parquet", edit=swap)
    rewrite_table(run, f"{REPORT_DIR}/report-rebalances.parquet", edit=swap)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "decisions_structure") == "decisions_structure_mismatch"
    # M2-A.3: the versionId string in the integer version column is now refused as a type fault of its own —
    # the same intent (the two fields are never conflated), pinned by a more precise code
    assert code_of(report, "signal_linkage") == "signal_version_not_integer"
    assert report["verdict"] == "rejected"


def test_C_frozen_params_digest_mismatch_is_rejected(run, expectations):
    edit_document(run, "invocation.json", lambda invocation: invocation["params"].__setitem__("top_n", 19))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "params_digest") == "params_digest_mismatch"
    assert report["verdict"] == "rejected"


def test_C_a_rank_score_changed_to_minus_999_is_rejected(run, expectations):
    def sink(table):
        values = column_values(table, "value")
        values[0] = -999.0
        return set_column(table, "value", values)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=sink)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "signal_linkage") == "signal_value_mismatch"
    assert report["verdict"] == "rejected"


def test_C_a_lost_returned_signal_file_is_a_structured_rejection(run, expectations, materials):
    (run.root / "library-values.parquet").unlink()    # returned by the contract, gone on disk
    report = consume_materials(materials, expectations)   # must not raise
    assert code_of(report, "references_exist") == "reference_file_missing"
    assert code_of(report, "artifact:signals") == "reference_file_missing"
    assert statuses(report)["signals_shape"]["status"] == "not_run"
    assert report["verdict"] == "rejected"
    assert "evidence_consumer_error" not in statuses(report)
    assert "library-values.parquet" not in report["digests"]
    assert str(run.root) not in json.dumps(report)    # and the answer carries no machine path


def test_C_a_corrupt_parquet_report_is_a_structured_rejection(run, expectations):
    (run.root / REPORT_DIR / "report-orders.parquet").write_bytes(b"not parquet at all")
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:orders") == "reference_unreadable"
    assert report["verdict"] == "rejected"
    assert "evidence_consumer_error" not in statuses(report)


def test_C_a_file_that_changes_while_being_consumed_is_reported_unstable(run, expectations, materials, monkeypatch):
    seen: dict[str, str] = {}

    def flaky(self, name):
        if name not in seen:
            seen[name] = "0" * 64
            return seen[name]
        return "1" * 64            # the content changed between the first read and the re-check

    monkeypatch.setattr(evidence.ReferenceSet, "sha256", flaky)
    report = consume_materials(materials, expectations)
    assert code_of(report, "digests_stable") == "digest_unstable"
    assert report["verdict"] == "rejected"


def test_C_checks_are_separated_by_phase_and_unexecuted_checks_are_never_passed(run, expectations, materials):
    report = consume_materials(narrowed(materials, {"invocation.json"}), expectations)
    assert code_of(report, "artifact:invocation") == "reference_missing"
    assert statuses(report)["params_digest"]["status"] == "not_run"
    assert statuses(report)["signal_pin"]["status"] == "not_run"
    assert statuses(report)["ranked_within_constituents"]["status"] == "not_run"
    for entry in report["checks"]:
        assert entry["status"] != "passed" or entry["phase"] in {"structure", "content"}
    assert report["phases"]["content"]["notRun"] > 0
    assert report["verdict"] == "rejected"


# ── problem D: the signal join contract ──────────────────────────────────────────────────────────────────────────────


def test_D_the_fixture_follows_the_native_signal_join_contract(run):
    """The fixture itself must satisfy what the real pilot proved: ts_init == ranking.ts_available, ts_event
    <= ts_init, one score everywhere, integer version, versionId string kept apart, publication time separate."""
    signals = parquet.read_table(run.root / "library-values.parquet").to_pylist()
    ranking = parquet.read_table(run.root / REPORT_DIR / "report-ranking.parquet").to_pylist()
    for row in signals:
        assert isinstance(row["version"], int) and row["version"] == SIGNAL_VERSION
        assert row["ts_event"] <= row["ts_init"]
        if row["ts_init"] in (SECTION_A_NS, SECTION_B_NS):
            assert row["ts_init"] in (SECTION_A_NS, SECTION_B_NS)
            assert row["ts_event"] == row["ts_init"] - LABEL_GAP_NS
    for row in ranking:
        matches = [signal for signal in signals if signal["instrument"] == row["instrument"]
                   and signal["ts_init"] == int(row["ts_available"])]
        assert len(matches) == 1
        assert matches[0]["value"] == row["value"] == score(21 - row["rank"])
    assert SIGNAL_PUBLISHED_AT > "2019-05-06"      # published after the last section — the honest anti-example
    invocation = json.loads((run.root / "invocation.json").read_text(encoding="utf-8"))
    item = invocation["libraryValues"]["items"][0]
    assert item["version"] == SIGNAL_VERSION and item["versionId"] == SIGNAL_VERSION_ID
    assert item["name"] == SIGNAL_NAME and item["fields"] == [SIGNAL_FIELD]
    assert len(signals) == 46 and len(ranking) == 40     # the frozen file is not a copy of the ranking


def test_D_a_future_signal_is_rejected(run, expectations):
    """The exact M2-A.1 fixture defect — signals stamped after the decision they feed — is now a rejection."""
    def push(table):
        stamps = column_values(table, "ts_init")
        stamps[0] = SECTION_A_NS + 3_600_000_000_000     # one hour after the decision section
        return set_column(table, "ts_init", stamps)
    rewrite_table(run, "library-values.parquet", edit=push)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "signal_linkage") == "signal_from_future"
    assert report["verdict"] == "rejected"


def test_D_a_wrong_signal_score_is_rejected(run, expectations):
    def bump(table):
        values = column_values(table, "value")
        values[5] = values[5] + 0.5
        return set_column(table, "value", values)
    rewrite_table(run, "library-values.parquet", edit=bump)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "signal_linkage") == "signal_value_mismatch"


def test_D_a_duplicate_signal_row_is_rejected(run, expectations):
    table = parquet.read_table(run.root / "library-values.parquet")
    adjusted = GoldenExpectations.from_dict({**run.expectations, "signalsRows": table.num_rows + 1})
    rewrite_table(run, "library-values.parquet", extra=table.slice(0, 1))
    report = consume_materials(materials_response(run), adjusted)
    assert code_of(report, "signal_linkage") == "signal_duplicate"
    assert report["verdict"] == "rejected"


def test_D_a_missing_signal_row_is_rejected(run, expectations):
    table = parquet.read_table(run.root / "library-values.parquet")
    adjusted = GoldenExpectations.from_dict({**run.expectations, "signalsRows": table.num_rows - 1})
    rewrite_table(run, "library-values.parquet", edit=lambda t: t.slice(1))
    report = consume_materials(materials_response(run), adjusted)
    assert code_of(report, "signal_linkage") == "signal_not_available_at_section"
    assert report["verdict"] == "rejected"


def test_D_nan_and_inf_signal_values_are_rejected(run, expectations):
    def poison(table):
        values = column_values(table, "value")
        values[1] = float("nan")
        values[2] = float("inf")
        return set_column(table, "value", values)
    rewrite_table(run, "library-values.parquet", edit=poison)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "signal_linkage") == "signal_value_not_finite"
    assert report["verdict"] == "rejected"

    def poison_ranking(table):
        values = column_values(table, "value")
        values[0] = float("nan")
        return set_column(table, "value", values)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=poison_ranking)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "signal_linkage") == "signal_value_not_finite"


def test_D_duplicate_or_broken_ranks_are_rejected(run, expectations):
    def clash(table):
        ranks = column_values(table, "rank")
        ranks[1] = ranks[0]                    # two rows claim rank 1 inside one section
        return set_column(table, "rank", ranks)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=clash)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "ranking_integrity") == "ranking_duplicate_rank"
    assert report["verdict"] == "rejected"


def test_D_signal_rows_are_not_required_to_equal_ranking_rows(run, expectations, materials):
    report = consume_materials(materials, expectations)
    assert report["gold"]["signalsRows"] == 46
    assert report["gold"]["rankingRows"] == 40
    assert report["gold"]["signalLinkedRows"] == 40      # the join, not a row-count comparison
    assert failures(report) == []


# ── problem E: per-section constituents through the real identity chain ─────────────────────────────────────────────


def test_E_a_non_example_section_symbol_swap_is_rejected(run, expectations):
    """The reviewer's exact scenario: the *first* decision section's stock is swapped, the example period stays
    intact — the per-section check must still refuse."""
    def swap(table):
        instruments = column_values(table, "instrument")
        instruments[0] = UNKNOWN_NATIVE               # section A row; the example lives in section B
        return set_column(table, "instrument", instruments)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=swap)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "ranked_within_constituents") == "identity_mapping_gap"
    assert code_of(report, "signal_linkage") == "signal_not_available_at_section"
    assert statuses(report)["members_at_example"]["status"] == "passed"   # the example period is untouched
    assert report["verdict"] == "rejected"


def test_E_future_join_and_exited_members_are_refused(run, expectations):
    from tests.unit.recommendation_evidence_fixture import _native
    def swap(table):
        instruments = column_values(table, "instrument")
        instruments[0] = _native(21)                  # joins 2020-01-01: not yet a member in 2019
        instruments[1] = _native(23)                  # left 2017-12-31: no longer a member
        return set_column(table, "instrument", instruments)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=swap)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "ranked_within_constituents") == "ranked_outside_constituents"
    outside = statuses(report)["ranked_within_constituents"]["outside"]
    assert len(outside) == 2
    assert report["verdict"] == "rejected"


def test_E_duplicate_or_conflicting_identity_mappings_are_refused(run, expectations):
    def conflict(info):
        info["sources"].append({"nativeInstrument": info["sources"][0]["nativeInstrument"],
                                "instrument": {"instrumentId": "vi2_conflicting", "symbol": "600220.SH",
                                               "displaySymbol": "600220.SH"}})
    edit_document(run, "info.json", conflict)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "identity_mapping") == "identity_mapping_conflict"
    assert report["verdict"] == "rejected"


def test_E_a_member_known_only_after_the_decision_is_refused(run, expectations):
    LATE_KNOWN_AT = 1_553_875_200_000              # 2019-03-29: after section A, before section B
    def late(invocation):
        invocation["index"]["members"][4]["knownAt"] = LATE_KNOWN_AT   # slot 5, ranked at section A
    edit_document(run, "invocation.json", late)
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["ranked_within_constituents"]
    assert entry["status"] == "failed" and entry["code"] == "ranked_outside_constituents"
    assert entry["outside"][0]["section"].startswith("2019-01-11")     # the knownAt-not-yet section
    assert len(entry["outside"]) == 1                                  # section B still holds the member
    assert report["verdict"] == "rejected"


def test_E_cross_period_membership_is_enforced_per_section(run, expectations):
    def early_exit(invocation):
        # slot 7 leaves between the sections: member at 2019-01-11, gone by 2019-05-06
        invocation["index"]["members"][6]["effectiveUntil"] = 1_554_067_199_999
    edit_document(run, "invocation.json", early_exit)
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["ranked_within_constituents"]
    assert entry["status"] == "failed" and entry["code"] == "ranked_outside_constituents"
    assert entry["outside"][0]["section"].startswith("2019-05-06")
    assert report["verdict"] == "rejected"


def test_E_identity_never_replaces_the_stable_chain(run, expectations):
    """Symbols alone cannot satisfy the membership rule: the display map is only an auxiliary view."""
    def scramble(invocation):
        for entry in invocation["display"]:
            entry["symbol"] = "XX" + entry["symbol"][2:]   # break the display codes
    edit_document(run, "invocation.json", scramble)
    report = consume_materials(materials_response(run), expectations)
    # membership is checked through instrumentId, so ranking-vs-members still agrees…
    assert statuses(report)["ranked_within_constituents"]["status"] == "passed"
    # …but the display/instruments cross-check catches the broken auxiliary map
    assert code_of(report, "display_matches_info") == "identity_mapping_conflict"
    assert code_of(report, "example_ranked") == "example_rank_mismatch"
    assert report["verdict"] == "rejected"


# ── the M2-A.1 reviewer counter-examples, kept on the rebuilt fixture ────────────────────────────────────────────────


def test_counterexample_a_missing_invocation_reference(run, expectations, materials):
    report = consume_materials(narrowed(materials, {"invocation.json"}), expectations)
    assert code_of(report, "artifact:invocation") == "reference_missing"
    assert report["verdict"] == "rejected"
    assert "invocation.json" not in report["consumedReferences"]
    assert statuses(report)["ranked_within_constituents"]["status"] == "not_run"


def test_counterexample_b_missing_result_index_reference(run, expectations, materials):
    report = consume_materials(narrowed(materials, {"output/result-index.json"}), expectations)
    assert code_of(report, "result_index_readable") == "reference_missing"
    assert report["verdict"] == "rejected"


def test_counterexample_c_zero_row_decisions_report(run, expectations):
    rewrite_table(run, f"{REPORT_DIR}/report-rebalances.parquet", drop=2)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:decisions") == "index_row_mismatch"   # the index still declares the real rows
    assert code_of(report, "decisions_structure") == "decisions_structure_mismatch"
    assert report["verdict"] == "rejected"


def test_counterexample_d_zero_row_signal_file(run, expectations):
    rewrite_table(run, "library-values.parquet", drop=46)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "signals_shape") == "signals_row_mismatch"
    assert report["verdict"] == "rejected"


def test_counterexample_e_wrong_content_run_or_version(run, expectations, materials):
    materials = dict(materials)
    materials["paths"] = {**materials["paths"],
                          f"{REPORT_DIR}/report-orders.parquet": materials["paths"][f"{REPORT_DIR}/report-account.parquet"]}
    report = consume_materials(materials, expectations)
    codes = {entry["code"] for entry in report["checks"]
             if entry["check"] == "report:orders" and entry["status"] == "failed"}
    assert codes == {"index_row_mismatch", "index_columns_mismatch", "report_columns_mismatch"}
    assert report["verdict"] == "rejected"

    materials = materials_response(run)
    materials["runId"] = "run-not-this-one"
    report = consume_materials(materials, expectations)
    assert code_of(report, "run_identity") == "run_identity_mismatch"

    def swap_version(table):
        column = [SIGNAL_VERSION] * table.num_rows
        column[0] = 2
        return set_column(table, "version", column)
    rewrite_table(run, f"{REPORT_DIR}/report-rebalances.parquet", edit=swap_version)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "decisions_structure") == "decisions_structure_mismatch"


def test_counterexample_f_duplicate_or_missing_report_titles(run, expectations):
    def duplicate(index):
        index["artifacts"] = index["artifacts"] + [dict(index["artifacts"][0])]
    edit_document(run, "output/result-index.json", duplicate)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:ranking") == "report_title_duplicate"
    assert report["verdict"] == "rejected"

    def missing(index):
        index["artifacts"] = [entry for entry in index["artifacts"] if entry["title"] != "Signal ranking"]
    edit_document(run, "output/result-index.json", missing)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:ranking") == "report_missing"


def test_counterexample_g_a_tampered_weight_with_unchanged_row_counts(run, expectations):
    def bump(table):
        weights = column_values(table, "weight")
        weights[0] = weights[0] + 0.01
        return set_column(table, "weight", weights)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=bump)
    report = consume_materials(materials_response(run), expectations)
    assert statuses(report)["report:ranking"]["status"] == "passed"   # rows/columns still agree with the index
    assert code_of(report, "targets_structure") == "targets_structure_mismatch"
    assert report["verdict"] == "rejected"
    assert "index_row_mismatch" not in {entry.get("code") for entry in report["checks"]}


def test_counterexample_h_a_file_on_disk_but_not_returned_is_invisible(run, expectations, materials):
    returned = narrowed(materials, {"library-values.parquet"})
    assert (run.root / "library-values.parquet").is_file()
    with opened_files() as opened:
        report = consume_materials(returned, expectations)
    assert code_of(report, "artifact:signals") == "reference_missing"
    assert report["verdict"] == "rejected"
    assert "library-values.parquet" not in report["consumedReferences"]
    authorized = set(returned["paths"].values())
    touched_inside = {path for path in opened if str(run.root) in path}
    assert touched_inside <= authorized
    assert str(run.root / "library-values.parquet") not in touched_inside


def test_counterexample_i_a_top_ten_only_ranking_is_not_a_full_evidence_pass(run, expectations):
    def keep_top_ten(table):
        ranks = column_values(table, "rank")
        return table.filter(pa.array([value <= 10 for value in ranks]))
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=keep_top_ten)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:ranking") == "index_row_mismatch"
    assert code_of(report, "decisions_ranking_agree") == "decisions_ranking_mismatch"
    assert code_of(report, "targets_structure") == "targets_structure_mismatch"
    assert code_of(report, "ranked_at_example") == "ranked_at_example_mismatch"
    assert report["verdict"] == "rejected"


def test_a_failed_table_file_channel_is_a_limitation_never_a_pass():
    timeout = [{"code": "read_run_table_timeout",
                "note": "format=file channel answered a timeout (not the known empty-struct Arrow error)"}]
    merged = apply_limitations({"verdict": "passed", "limitations": []}, timeout)
    assert merged["verdict"] == "degraded"  # a partial result can never claim a full pass
    degraded = {"verdict": "degraded", "limitations": [{"code": "source_workspace_unproven"}]}
    merged = apply_limitations(degraded, timeout)
    assert merged["verdict"] == "degraded"  # and a limitation never upgrades anything
    assert len(merged["limitations"]) == 2
    rejected = {"verdict": "rejected", "limitations": []}
    assert apply_limitations(rejected, timeout)["verdict"] == "rejected"
    assert apply_limitations(degraded, []) == degraded


def test_pilot8_expectations_refuse_the_synthetic_run(run, materials):
    report = consume_materials(materials, expectations_of("pilot8-csi500-lowvol-monthly"))
    assert report["verdict"] == "rejected"
    codes = {entry["code"] for entry in failures(report)}
    assert "run_identity_mismatch" in codes


# ── M2-A.3: the ten independent reviewer counter-examples, each written before its fix ───────────────────────────────
#
# All ten were demonstrated against the M2-A.2 consumer (archived run:
# output/recommendation-m2a3/prefix-repro/prefix-results.json — ten of the twelve scenario variants answered
# ``passed`` there). Each test below locks its scenario to a structured rejection, and the #8-shaped
# equal-weight Top-N semantics (pilot lines 140–173, re-derived inside this module, never imported from it):
# per accepted section the ranked symbols are unique, their stable ids are unique, weights are finite and
# non-negative, the positive weights are exactly the top-N ranks, and every positive target agrees with the
# ledger's own positive target entries — cash and explicit zero entries are separate facts, and the targets
# are never derived from orders, fills or positions.

PROVEN_OWNERSHIP = {"verified": True, "code": None, "objectId": "x", "runId": "x", "scope": "workspace",
                    "stateFilter": "completed", "runWorkspaceId": "seed", "pages": 1}


def verified_report(run, expectations) -> dict:
    """The scenario verdicts the reviewer saw: content checks on a run whose workspace ownership is proven."""
    return consume_materials(materials_response(run), expectations, ownership=PROVEN_OWNERSHIP)


def duplicate_instrument_edit():
    """Scenario 1's exact tamper: the rank-2 row of the first section carries the rank-1 row's instrument and
    its corresponding score, so the frozen-signal join keeps holding — only the duplication is wrong."""
    def edit(table):
        instruments = column_values(table, "instrument")
        values = column_values(table, "value")
        instruments[1], values[1] = instruments[0], values[0]
        return set_column(set_column(table, "instrument", instruments), "value", values)
    return edit


def slot_weight_edit(slots_and_weights: dict[int, float]):
    """Rewrite ranking weights by engine slot (slot = 21 - rank), leaving everything else untouched."""
    def edit(table):
        weights = column_values(table, "weight")
        for index, row in enumerate(table.to_pylist()):
            slot = 21 - int(row["rank"])
            if slot in slots_and_weights:
                weights[index] = slots_and_weights[slot]
        return set_column(table, "weight", weights)
    return edit


def ledger_targets_edit(mutate):
    """Rewrite the ledger's targets JSON per section (``at`` is milliseconds)."""
    def edit(table):
        rows = table.to_pylist()
        for row in rows:
            row["targets"] = json.dumps(mutate(int(row["at"]), json.loads(row["targets"])))
        return pa.Table.from_pylist(rows, schema=table.schema)
    return edit


def test_M2A3_1_two_ranks_of_one_section_sharing_an_instrument_are_rejected(run, expectations):
    """Scenario 1: the same instrument at two ranks of one section must be a structured rejection, not two
    rows that both pass the signal join (fix-前 the whole report came back ``passed``)."""
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=duplicate_instrument_edit())
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "ranking_integrity") == "ranking_duplicate_instrument"
    assert report["verdict"] == "rejected"


def test_M2A3_2_swapped_positive_and_zero_weights_are_no_longer_the_top_n(run, expectations):
    """Scenario 2: exchanging a positive weight with a zero weight keeps the count (18) and the invested total
    (0.855) and even keeps the ledger consistent — but the positive set is no longer ranks 1..N, which must be
    refused (fix-前: ``passed``)."""
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet",
                  edit=slot_weight_edit({20: 0.0, 2: WEIGHT_EACH}))
    rewrite_table(run, "output/strategy/rebalances.parquet", edit=ledger_targets_edit(
        lambda at, targets: {**{k: v for k, v in targets.items() if k != _code(20)}, _code(2): WEIGHT_EACH}))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "targets_top_n") == "targets_not_top_n"
    assert report["gold"]["positiveTargets"] == 36      # count preserved — the shape is what failed
    assert report["verdict"] == "rejected"


def test_M2A3_3_a_negative_weight_is_rejected(run, expectations):
    """Scenario 3: a zero weight turned into -0.5 keeps every positive row and the invested total unchanged;
    weights are finite **and non-negative** (fix-前: ``passed``)."""
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=slot_weight_edit({1: -0.5}))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "ranking_integrity") == "ranking_weight_negative"
    assert report["verdict"] == "rejected"


def test_M2A3_4_a_cleared_non_example_ledger_targets_map_is_rejected(run, expectations):
    """Scenario 4: emptying the *non-example* section's ledger targets must be caught per section — the
    example-period check alone cannot see it (fix-前: ``passed``)."""
    rewrite_table(run, "output/strategy/rebalances.parquet", edit=ledger_targets_edit(
        lambda at, targets: {} if at == SECTION_A_NS // 1_000_000 else targets))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "targets_ledger_agree") == "ledger_targets_mismatch"
    assert statuses(report)["example_decision"]["status"] == "passed"   # the example period is intact
    assert report["verdict"] == "rejected"


def test_M2A3_5_a_registered_name_cannot_be_copied_into_an_inline_set():
    """Scenario 5 (identity half): a registered baseline name binds uniquely to its full registered set; an
    inline dict that carries the name plus its own keys is an impersonation attempt and is refused (fix-前 the
    inline keys silently replaced the registered set under the registered name)."""
    assert expectations_of({"name": "pilot8-csi500-lowvol-monthly"}) is PILOT8
    with pytest.raises(ValueError):
        expectations_of({"name": "pilot8-csi500-lowvol-monthly", "decisions": 2})
    with pytest.raises(ValueError):
        expectations_of({"name": "pilot8-csi500-lowvol-monthly", "rankingRows": 40})


def test_M2A3_5b_a_name_only_selection_behaves_as_the_registered_set(run):
    """Scenario 5 (behaviour half): ``{"name": "pilot8-…"}`` must verify like the registered baseline — which
    refuses this synthetic run (fix-前 the empty inline set branded ``pilot8`` answered ``passed``)."""
    resolved = expectations_of({"name": "pilot8-csi500-lowvol-monthly"})
    assert resolved is PILOT8
    report = verified_report(run, resolved)
    assert report["verdict"] == "rejected"
    assert report["expectations"] == "pilot8-csi500-lowvol-monthly"
    assert report["expectationSet"]["source"] == "registered"
    assert "run_identity_mismatch" in {entry["code"] for entry in failures(report)}


def test_M2A3_5c_an_incomplete_inline_set_cannot_claim_a_full_pass(run):
    """Scenario 5 (completeness half): a legal inline set that pins too little (only the run id) may verify,
    but it can never reach the full ``passed`` verdict — the report records what is missing."""
    partial = GoldenExpectations.from_dict({"name": "inline-partial", "runId": run.run_id})
    report = verified_report(run, partial)
    assert report["verdict"] == "degraded"
    assert report["expectationSet"]["complete"] is False
    assert report["expectationSet"]["missing"]
    assert report["expectationSet"]["source"] == "inline"
    assert "expectations_incomplete" in {limit["code"] for limit in report["limitations"]}
    assert failures(report) == []


def test_M2A3_5d_the_complete_synthetic_set_keeps_its_full_pass(run):
    """Scenario 5 (positive case): a complete, legal synthetic expectation set — this fixture's own — still
    verifies to ``passed`` under proven ownership, with its coverage recorded."""
    report = verified_report(run, GoldenExpectations.from_dict(run.expectations))
    assert report["verdict"] == "passed"
    assert report["expectationSet"]["complete"] is True
    assert report["expectationSet"]["missing"] == []
    assert "run_id" in report["expectationSet"]["pinned"] and "params_digest" in report["expectationSet"]["pinned"]
    assert failures(report) == []


def test_M2A3_6_two_natives_on_one_stable_instrument_id_are_rejected(run, expectations):
    """Scenario 6: two different engine natives mapped to the same stable instrumentId duplicate the stable
    target of a section — the identity mapping itself must refuse (fix-前: ``passed``)."""
    def collapse(info):
        info["sources"][1]["instrument"]["instrumentId"] = info["sources"][2]["instrument"]["instrumentId"]
    edit_document(run, "info.json", collapse)
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["identity_mapping"]
    assert entry["status"] == "failed" and entry["code"] == "identity_mapping_conflict"
    assert entry["duplicateInstrumentIds"]
    assert report["verdict"] == "rejected"


def test_M2A3_7_required_exclusion_evidence_cannot_be_silently_skipped(run, expectations):
    """Scenario 7: deleting ``invocation.index.exclusions`` while the expectations require the exclusion
    evidence must answer a failed (or not_run) check — never a report with the check simply absent
    (fix-前: the checks vanished and the verdict was ``passed``)."""
    edit_document(run, "invocation.json", lambda invocation: invocation["index"].pop("exclusions"))
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["exclusions_cross_check"]
    assert entry["status"] == "failed" and entry["code"] == "exclusions_inline_missing"
    assert statuses(report)["exclusions_shape"]["status"] == "not_run"
    assert report["verdict"] == "rejected"


def test_M2A3_8_required_identity_evidence_cannot_be_silently_skipped(run, expectations):
    """Scenario 8: deleting ``info.instruments`` while the expectations require the instrument identity count
    must fail the required check instead of dropping it (fix-前: ``passed`` without the check)."""
    edit_document(run, "info.json", lambda info: info.pop("instruments"))
    report = consume_materials(materials_response(run), expectations)
    entry = statuses(report)["instruments_shape"]
    assert entry["status"] == "failed" and entry["code"] == "instruments_reference_missing"
    assert statuses(report)["display_matches_info"]["status"] == "not_run"
    assert report["verdict"] == "rejected"


def test_M2A3_9_a_unique_title_prefix_is_no_longer_a_match(run, expectations):
    """Scenario 9: retitling ``Signal ranking`` to ``Signal ranking obsolete`` must not resolve through the
    unique prefix — only exact titles and the explicit ``Title · qualifier`` forms are supported
    (fix-前: ``passed`` through the prefix fallback)."""
    def retitle(index):
        for entry in index["artifacts"]:
            if entry["title"] == "Signal ranking":
                entry["title"] = "Signal ranking obsolete"
    edit_document(run, "output/result-index.json", retitle)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "report:ranking") == "report_missing"
    assert report["verdict"] == "rejected"


@pytest.mark.parametrize("target,check,code", [
    ("signals", "signal_linkage", "signal_version_not_integer"),
    ("decisions", "decisions_structure", "decision_version_not_integer"),
    ("rank", "ranking_integrity", "ranking_rank_not_integer"),
])
def test_M2A3_10_boolean_true_is_never_an_integer_version_or_rank(run, expectations, target, check, code):
    """Scenario 10: integer ``1`` replaced by ``True`` must be refused everywhere strict integers are required —
    the frozen signal version, the decision version and the ranking rank (fix-前 signal/decision answered
    ``passed`` because ``True == 1``)."""
    def booleanise(table, column):
        return set_column(table, column, pa.array([True] * table.num_rows, type=pa.bool_()))
    if target == "signals":
        rewrite_table(run, "library-values.parquet", edit=lambda t: booleanise(t, "version"))
    elif target == "decisions":
        rewrite_table(run, f"{REPORT_DIR}/report-rebalances.parquet", edit=lambda t: booleanise(t, "version"))
    else:
        rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=lambda t: booleanise(t, "rank"))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, check) == code
    assert report["verdict"] == "rejected"


def test_M2A3_positive_fixture_carries_explicit_zero_targets_and_the_new_checks_pass(run, expectations):
    """The #8-shaped positive case: per section the ledger carries the 18 positive targets, the two explicit
    zero targets of the ranked-but-not-selected slots and the cash weight as separate facts — and the new
    per-section checks (unique symbols, top-N ranks, non-negative finite weights, ledger agreement) all pass."""
    ledger = parquet.read_table(run.root / "output/strategy/rebalances.parquet").to_pylist()
    for row in ledger:
        targets = json.loads(row["targets"])
        positive = {k: v for k, v in targets.items() if k not in ("CASH",) and v > 0}
        zeros = {k for k, v in targets.items() if k != "CASH" and v == 0}
        assert len(positive) == 18 and abs(sum(positive.values()) - 0.855) < 1e-9
        assert zeros == {_code(1), _code(2), FORMER_CODE}          # ranked slots 20/19 + former universe member at 0
        assert abs(targets["CASH"] - 0.145) < 1e-9
    report = consume_materials(materials_response(run), expectations)
    assert statuses(report)["targets_top_n"]["status"] == "passed"
    assert statuses(report)["targets_ledger_agree"]["status"] == "passed"
    assert statuses(report)["ranking_integrity"]["status"] == "passed"
    assert failures(report) == []
    assert report["gold"]["positiveTargets"] == 36


# ── M2-B: the two boundary findings of the independent acceptance review ─────────────────────────────────────────────


@pytest.mark.parametrize("bad", [-0.5, None, True, "0.0475", float("nan")])
def test_M2B_an_illegal_ledger_weight_is_rejected_before_classification(run, expectations, bad):
    """The reviewer swapped an explicit zero weight for -0.5 (and for null): the consumer classified weights into
    positive / zero / ignored and the illegal value fell through every class. Every non-cash ledger weight must be
    a legal finite non-negative number *before* classification — booleans, negatives, nulls, strings and
    non-finite numbers refuse the section."""
    def poison(at, targets):
        return {k: (bad if k == _code(2) else v) for k, v in targets.items()}
    rewrite_table(run, "output/strategy/rebalances.parquet", edit=ledger_targets_edit(poison))
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "targets_ledger_agree") == "ledger_targets_invalid_weight"
    assert report["verdict"] == "rejected"


def test_M2B_an_illegal_cash_entry_is_rejected(run, expectations):
    """Cash is its own fact, checked separately: a null or negative cash line cannot pass as ``not present``."""
    for bad in (None, -0.145):
        def poison(at, targets):
            return {**targets, "CASH": bad}
        rewrite_table(run, "output/strategy/rebalances.parquet", edit=ledger_targets_edit(poison))
        report = consume_materials(materials_response(run), expectations)
        assert code_of(report, "targets_ledger_agree") == "ledger_cash_mismatch"
        assert report["verdict"] == "rejected"


def test_M2B_a_rank_swap_between_distinct_scores_is_rejected(run, expectations):
    """The reviewer swapped ranks 1 and 2 keeping instruments, scores, weights and frozen signals unchanged:
    rank continuity alone called it ``passed``. The original strategy's ordering semantics — the frozen published
    score ascending along the rank column, per section — is now verified row by row."""
    def swap(table):
        ranks = column_values(table, "rank")
        ranks[0], ranks[1] = ranks[1], ranks[0]        # section A: ranks 1 and 2 exchange rows
        return set_column(table, "rank", ranks)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=swap)
    report = consume_materials(materials_response(run), expectations)
    assert code_of(report, "ranking_order") == "ranking_order_mismatch"
    assert statuses(report)["ranking_integrity"]["status"] == "passed"   # continuity alone does not catch it
    assert report["verdict"] == "rejected"


def test_M2B_tied_scores_keep_the_original_order_and_are_not_invented(run, expectations):
    """Equal frozen scores may occupy adjacent ranks in the engine's own order — the consumer verifies order
    against the pinned direction without inventing a tie-break rule of its own."""
    tied = (score(19) + score(18)) / 2                  # between the neighbours of ranks 2 and 3
    def tie_ranking(table):
        values = column_values(table, "value")
        values[1] = values[2] = tied                    # section A: slots 19 and 18 (ranks 2 and 3) tie
        return set_column(table, "value", values)
    rewrite_table(run, f"{REPORT_DIR}/report-ranking.parquet", edit=tie_ranking)
    def tie_signals(table):
        values = column_values(table, "value")
        for index, row in enumerate(table.to_pylist()):
            if int(row["ts_init"]) == SECTION_A_NS and row["instrument"] in (_native(19), _native(18)):
                values[index] = tied
        return set_column(table, "value", values)
    rewrite_table(run, "library-values.parquet", edit=tie_signals)
    report = consume_materials(materials_response(run), expectations)
    assert statuses(report)["ranking_order"]["status"] == "passed"
    assert failures(report) == []


def test_M2B_the_order_direction_is_a_pinned_contract_fact_not_a_hardcoded_rule(run):
    """The ordering direction belongs to the pinned contract: the same run verified against a contract that pins
    the opposite direction refuses — the consumer never silently assumes a direction."""
    descending = GoldenExpectations.from_dict({**run.expectations, "rankingDirection": "descending"})
    report = consume_materials(materials_response(run), descending)
    assert code_of(report, "ranking_order") == "ranking_order_mismatch"
    ascending = GoldenExpectations.from_dict({**run.expectations, "rankingDirection": "ascending"})
    report = consume_materials(materials_response(run), ascending)
    assert statuses(report)["ranking_order"]["status"] == "passed"
