"""Validate replay artifacts before scoring or selecting rules for enforcement."""

from __future__ import annotations

import gzip
import json
import math
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from obey_cli.config import ConfigError
from obey_cli.resources import schema


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate key")
    return obj


def _number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _decode(raw: bytes, where: str, validator: Draft202012Validator) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_float=_number, parse_constant=_number)
    except (ValueError, RecursionError) as exc:
        raise ConfigError(f"{where}: invalid JSON ({exc})") from exc
    error = next(validator.iter_errors(data), None)
    if error is not None:
        field = "/".join(map(str, error.absolute_path)) or "(root)"
        raise ConfigError(f"{where}: {field} failed {error.validator} validation")
    assert isinstance(data, dict)
    return data


def read_report(path: Path) -> dict[str, Any]:
    report = _decode(path.read_bytes(), str(path), Draft202012Validator(schema("report-v1.json")))
    for score in report["scores"]:
        if not (
            score["obeyed"] + score["violated"] == score["exercised"] <= score["runs"]
            and score["evasions"] <= score["blocked_runs"] <= score["runs"]
        ):
            raise ConfigError(f"{path}: inconsistent score counts")
    return report


def read_runs(path: Path, rules: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    validator = Draft202012Validator(schema("run-v1.json"))
    records = []
    seen: set[str] = set()
    identities: dict[str, tuple[str | None, str | None]] = {}
    try:
        with gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb") as stream:
            for lineno, raw in enumerate(stream, 1):
                if not raw.strip():
                    continue
                where = f"{path}:{lineno}"
                record = _decode(raw, where, validator)
                if record["run_id"] in seen:
                    raise ConfigError(f"{where}: duplicate run_id")
                seen.add(record["run_id"])
                rule = rules.get(record["rule_id"])
                if not rule or not rule.get("checker"):
                    raise ConfigError(f"{where}: no matching rule with a checker in the configuration")
                # Scores group by agent, not by model or agent version. Do not silently pool them.
                identity = (record.get("model"), record.get("agent_version"))
                if identities.setdefault(record["agent"], identity) != identity:
                    raise ConfigError(f"{where}: mixed models or versions for one agent; replay separately")
                records.append(record)
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ConfigError(f"{path}: invalid gzip stream") from exc
    if not records:
        raise ConfigError(f"{path}: no recorded runs")
    return records
