"""Production entry points, using recorded or fake data only."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from obey_cli.cli import main
from obey_cli.config import ConfigError, load, validate
from obey_cli.replay import read_report
from obey_cli.resources import data_path, schema
from obey_cli.runner.ledger import BudgetExceeded, Entry, Ledger
from obey_cli.runner.orchestrate import PlannedRun, execute_all, model_price

DEMO = data_path("demo")
RUNS = DEMO / "runs" / "before.jsonl.gz"


@pytest.mark.parametrize("rules", [None, 42, [None], [1], [{"id": []}], {}, "not a list"])
def test_bad_rules_are_validation_errors(rules: Any) -> None:
    assert validate({"version": 1, "rules": rules})


@pytest.mark.parametrize("text", ["version: 1\nversion: 1", "rules: [{id: one, id: two}]", "true: []"])
def test_ambiguous_yaml_rejected(tmp_path: Path, text: str) -> None:
    path = tmp_path / "obey.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError, match="duplicate or non-string key"):
        load(path)


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--budget", "nan"),
        ("--budget", "-1"),
        ("--run-cap", "inf"),
        ("--trials", "0"),
        ("--baseline-trials", "-1"),
        ("--concurrency", "0"),
    ],
)
def test_bad_limits_rejected_before_io(flag: str, value: str) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["run", flag, value])
    assert exc.value.code == 2


def test_demo_and_gzip_replay_produce_schema_valid_reports(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    validator = Draft202012Validator(schema("report-v1.json"))
    assert main(["demo", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    validator.validate(data)
    assert data["compare"]["rows"]
    assert main(["report", str(RUNS), "--repo", str(DEMO), "--format", "json"]) == 0
    before = json.loads(capsys.readouterr().out)
    validator.validate(before)
    assert before["scores"] == [s for s in data["scores"] if s["arm"] != "enforced"]
    path = tmp_path / "before.json"
    path.write_text(json.dumps(before))
    assert read_report(path) == before
    before["scores"][0]["violated"] += 1
    path.write_text(json.dumps(before))
    with pytest.raises(ConfigError, match="inconsistent"):
        read_report(path)


@pytest.mark.parametrize("bad", [b"", b"[]", b"{", b'{"a":1,"a":2}', b'{"a":1e999}', b"\xff", b"false"])
def test_no_partial_json_for_invalid_runs(tmp_path: Path, bad: bytes, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_bytes(bad)
    assert main(["report", str(path), "--repo", str(DEMO), "--format", "json"]) == 1
    printed = capsys.readouterr()
    assert not printed.out and str(path) in printed.err


@pytest.mark.parametrize(
    "field,value",
    [
        ("events", [None]),
        ("rule_id", "no-such-rule"),
        ("model", "a-different-model"),
        ("usage", {"cost_usd": -1}),
        ("schema", "unexpected"),
        ("arm", "nonsense"),
        ("hook_log", [1]),
        ("run_id", None),
    ],
)
def test_invalid_or_duplicate_record_is_not_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, value: Any
) -> None:
    with gzip.open(RUNS, "rt") as stream:
        first = json.loads(next(stream))
        second = json.loads(next(stream))
    second[field] = value if field != "run_id" else first["run_id"]
    path = tmp_path / "runs.jsonl"
    path.write_text(json.dumps(first) + "\n" + json.dumps(second))
    assert main(["report", str(path), "--repo", str(DEMO), "--format", "json"]) == 1
    printed = capsys.readouterr()
    assert not printed.out and f"{path}:2" in printed.err


def test_zero_cost_is_distinct_from_unknown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with gzip.open(RUNS, "rt") as stream:
        record = json.loads(next(stream))
    record["usage"]["cost_usd"] = 0
    path = tmp_path / "runs.jsonl"
    path.write_text(json.dumps(record))
    assert main(["report", str(path), "--repo", str(DEMO), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["cost"]["per_run_usd"] == 0


@pytest.mark.parametrize("cost", [float("inf"), float("nan"), -1.0])
def test_ledger_rejects_bad_cost_before_writing(tmp_path: Path, cost: float) -> None:
    ledger = Ledger(tmp_path / "ledger", 1.0)
    with pytest.raises(ValueError):
        ledger.record(Entry(0.0, "r", "agent", "m", cost_usd=cost))
    assert not ledger.path.exists()
    ledger.path.write_text('{"cost_usd": NaN}\n')
    with pytest.raises(BudgetExceeded, match="cannot verify spend"):
        ledger.check(0.01)


def test_bad_checker_regex_is_not_installable() -> None:
    config = load(DEMO / "obey.yaml")
    config["rules"][0]["checker"] = {"type": "command_forbidden", "params": {"patterns": ["["]}}
    assert validate(config)


@pytest.mark.parametrize(
    "price", [{"prompt": "1"}, {"prompt": "inf", "completion": 1}, {"prompt": 1, "completion": -1}]
)
def test_bad_model_price_is_unavailable(price: dict[str, Any]) -> None:
    class Client:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            return self

        def json(self) -> dict[str, Any]:
            return {"data": [{"id": "test", "pricing": price}]}

    assert model_price("test", Client()) == {}


def test_missing_price_is_not_free(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["run", "--repo", str(DEMO), "--model", "vendor/model", "--offline-price"]
    assert main([*args, "--estimate"]) == 0
    assert "unknown price" in capsys.readouterr().out
    assert main(args) == 2
    assert "cannot check the budget" in capsys.readouterr().err


def test_concurrent_runs_reserve_estimates(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger", 0.05)
    planned = [PlannedRun(f"run-{i}", {}, {}, "rule", i) for i in range(8)]
    barrier = Barrier(2, timeout=5)

    def fake(run: PlannedRun) -> dict[str, Any]:
        barrier.wait()
        return {
            "run_id": run.run_id,
            "rule_id": "r",
            "arm": "rule",
            "status": "ok",
            "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cost_usd": 0.02},
        }

    result = execute_all(
        planned, fake, ledger=ledger, per_run_estimate=0.02, concurrency=8, out=tmp_path / "runs.jsonl"
    )
    assert result.stopped and len(result.records) == 2
    assert ledger.spent() == pytest.approx(0.04)
