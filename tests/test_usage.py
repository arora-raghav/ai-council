"""Tests for read-only usage, latency, and estimated cost analysis."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ai_council.ledger import save_json
from ai_council.usage import (
    DEFAULT_PRICING_SOURCE,
    DEFAULT_PRICING_USD_PER_1M,
    aggregate_usage,
    load_pricing_table,
    summarize_run_usage,
    validate_pricing_table,
)


def _write_state(run_dir: Path, state: dict) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    save_json(run_dir / "state.json", state)
    return run_dir


def test_normalizes_openai_anthropic_gemini_and_preserves_missing_as_none(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-formats"
    state = {
        "run_id": "run-123",
        "status": "complete",
        "operations": {
            "brief": {
                "role": "coordinator",
                "status": "done",
                "model": "openai/gpt-5",
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                    "prompt_tokens_details": {"cached_tokens": 200},
                },
                "duration_ms": 420,
            },
            "intake-1": {
                "role": "intake",
                "status": "done",
                "model": "anthropic/claude-opus-4-6",
                "usage": {
                    "input_tokens": 2000,
                    "output_tokens": 1000,
                    "cache_read_input_tokens": 400,
                    "cache_creation_input_tokens": 100,
                },
                "duration_ms": 950,
            },
            "iteration-1-critic": {
                "role": "critic",
                "status": "done",
                "model": "google/gemini-2.5-pro",
                "usage": {
                    "promptTokenCount": 400,
                    "candidatesTokenCount": 100,
                    "totalTokenCount": 500,
                    "cachedContentTokenCount": 50,
                },
                "duration_ms": 310,
            },
            "follow-up-1": {
                "role": "coordinator",
                "status": "done",
                "model": "openai/gpt-5",
                "usage": {},
            },
        },
    }
    _write_state(run_dir, state)

    summary = summarize_run_usage(run_dir)
    assert summary["run_id"] == "run-123"
    assert summary["status"] == "complete"
    assert summary["is_estimate"] is True
    assert summary["pricing_source"] == DEFAULT_PRICING_SOURCE

    by_name = {op["name"]: op for op in summary["operations"]}

    brief = by_name["brief"]
    assert brief["kind"] == "preflight"
    assert brief["input_tokens"] == 1000
    assert brief["output_tokens"] == 500
    assert brief["total_tokens"] == 1500
    assert brief["cache_read_input_tokens"] == 200
    assert brief["usage_status"] == "available"
    assert brief["duration_ms"] == 420
    # OpenAI prompt_tokens already includes cached_tokens; no double-counting.
    assert brief["estimated_cost_usd"] == pytest.approx((1000 * 1.25 + 500 * 10.0) / 1_000_000)

    intake = by_name["intake-1"]
    assert intake["kind"] == "helper"
    assert intake["input_tokens"] == 2000
    assert intake["output_tokens"] == 1000
    assert intake["total_tokens"] == 3000
    assert intake["cache_read_input_tokens"] == 400
    assert intake["cache_creation_input_tokens"] == 100
    expected_intake_cost = (2000 * 15.0 + 1000 * 75.0 + 400 * 1.5 + 100 * 18.75) / 1_000_000
    assert intake["estimated_cost_usd"] == pytest.approx(expected_intake_cost)

    critic = by_name["iteration-1-critic"]
    assert critic["kind"] == "council"
    assert critic["input_tokens"] == 400
    assert critic["output_tokens"] == 100
    assert critic["total_tokens"] == 500
    assert critic["cache_read_input_tokens"] == 50

    follow_up = by_name["follow-up-1"]
    assert follow_up["kind"] == "follow_up"
    assert follow_up["input_tokens"] is None
    assert follow_up["output_tokens"] is None
    assert follow_up["total_tokens"] is None
    assert follow_up["duration_ms"] is None
    assert follow_up["usage_status"] == "unavailable"
    assert follow_up["latency_status"] == "unavailable"
    assert follow_up["estimated_cost_usd"] is None
    assert follow_up["cost_status"] == "unavailable"

    totals = summary["totals"]
    assert totals["calls_total"] == 4
    assert totals["calls_done"] == 4
    assert totals["calls_incomplete"] == 0
    assert totals["usage_availability"] == "partial"
    assert totals["latency_availability"] == "partial"
    assert totals["cost_availability"] == "partial"
    assert totals["total_duration_ms"] == 420 + 950 + 310


def test_explicit_zero_tokens_preserved_while_missing_usage_is_none(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-zero-vs-none"
    _write_state(
        run_dir,
        {
            "run_id": "run-z",
            "status": "complete",
            "operations": {
                "brief": {
                    "role": "coordinator",
                    "status": "done",
                    "model": "openai/gpt-5",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    "duration_ms": 0,
                },
                "iteration-1-analyst": {
                    "role": "analyst",
                    "status": "started",
                    "model": "anthropic/claude-sonnet-4-6",
                },
                "iteration-1-critic": {
                    "role": "critic",
                    "status": "unknown",
                    "error_detail": "Request timed out",
                },
            },
        },
    )

    summary = summarize_run_usage(run_dir)
    by_name = {op["name"]: op for op in summary["operations"]}

    assert by_name["brief"]["input_tokens"] == 0
    assert by_name["brief"]["output_tokens"] == 0
    assert by_name["brief"]["total_tokens"] == 0
    assert by_name["brief"]["duration_ms"] == 0
    assert by_name["brief"]["usage_status"] == "available"
    assert by_name["brief"]["latency_status"] == "available"
    assert by_name["brief"]["estimated_cost_usd"] == 0.0
    assert by_name["brief"]["cost_status"] == "estimated"

    assert by_name["iteration-1-analyst"]["input_tokens"] is None
    assert by_name["iteration-1-analyst"]["output_tokens"] is None
    assert by_name["iteration-1-analyst"]["duration_ms"] is None
    assert by_name["iteration-1-analyst"]["estimated_cost_usd"] is None

    assert by_name["iteration-1-critic"]["status"] == "unknown"
    assert "error_detail" not in by_name["iteration-1-critic"]

    assert summary["totals"]["calls_incomplete"] == 2
    assert summary["totals"]["incomplete_operations"] == ["iteration-1-analyst", "iteration-1-critic"]
    assert summary["totals"]["usage_availability"] == "partial"


def test_reads_duration_ms_from_sibling_op_json_and_blocks_symlinks_and_traversal(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-op-json"
    outside_file = tmp_path / "outside.json"
    save_json(outside_file, {"duration_ms": 9999, "secret": "sk-should-never-be-read"})

    save_json(
        run_dir / "brief.json" if run_dir.exists() else (run_dir.mkdir(parents=True) or run_dir / "brief.json"),
        {
            "thread_id": "T-1",
            "model": "anthropic/claude-sonnet-4-6",
            "text": "raw reply",
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "duration_ms": 123,
        },
    )
    save_json(
        run_dir / "iteration-1-analyst.json",
        {
            "duration_ms": 456,
        },
    )
    # Traversal attempt in op name and symlinked op json must both be ignored safely.
    try:
        (run_dir / "iteration-1-critic.json").symlink_to(outside_file)
    except OSError as exc:
        if os.name == "nt":
            pytest.skip(f"Symlink creation unavailable on Windows: {exc}")
        raise

    state = {
        "run_id": "run-op",
        "status": "complete",
        "operations": {
            "brief": {
                "role": "coordinator",
                "status": "done",
                "model": "anthropic/claude-sonnet-4-6",
                "usage": {"input_tokens": 100, "output_tokens": 50},
                "duration_ms": 99,  # state.json value wins over sibling file
            },
            "iteration-1-analyst": {
                "role": "analyst",
                "status": "done",
                "model": "anthropic/claude-sonnet-4-6",
                "usage": {"input_tokens": 200, "output_tokens": 100},
            },
            "iteration-1-critic": {
                "role": "critic",
                "status": "done",
                "model": "google/gemini-2.5-pro",
                "usage": {"input_tokens": 300, "output_tokens": 100},
            },
            "../outside": {
                "role": "practical",
                "status": "done",
                "model": "openai/gpt-5",
                "usage": {"input_tokens": 10, "output_tokens": 10},
            },
        },
    }
    _write_state(run_dir, state)

    summary = summarize_run_usage(run_dir)
    by_name = {op["name"]: op for op in summary["operations"]}
    assert by_name["brief"]["duration_ms"] == 99
    assert by_name["iteration-1-analyst"]["duration_ms"] == 456
    assert by_name["iteration-1-critic"]["duration_ms"] is None
    assert by_name["../outside"]["duration_ms"] is None
    assert summary["totals"]["latency_availability"] == "partial"
    assert summary["totals"]["total_duration_ms"] == 99 + 456
    assert "sk-should-never-be-read" not in json.dumps(summary)


def test_cost_availability_unavailable_partial_and_estimated(tmp_path: Path) -> None:
    run_unknown_model = _write_state(
        tmp_path / "run-unknown-model",
        {
            "run_id": "run-u",
            "status": "complete",
            "operations": {
                "brief": {
                    "role": "coordinator",
                    "status": "done",
                    "model": "synthetic/custom-model",
                    "usage": {"input_tokens": 1000, "output_tokens": 500},
                    "duration_ms": 100,
                }
            },
        },
    )
    summary_unknown = summarize_run_usage(run_unknown_model)
    assert summary_unknown["totals"]["usage_availability"] == "complete"
    assert summary_unknown["totals"]["estimated_cost_usd"] is None
    assert summary_unknown["totals"]["cost_availability"] == "unavailable"

    run_partial_cost = _write_state(
        tmp_path / "run-partial-cost",
        {
            "run_id": "run-p",
            "status": "complete",
            "operations": {
                "brief": {
                    "role": "coordinator",
                    "status": "done",
                    "model": "openai/gpt-5",
                    "usage": {"input_tokens": 1_000_000, "output_tokens": 0},
                    "duration_ms": 100,
                },
                "iteration-1-analyst": {
                    "role": "analyst",
                    "status": "done",
                    "model": "synthetic/unpriced",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                    "duration_ms": 200,
                },
            },
        },
    )
    summary_partial = summarize_run_usage(run_partial_cost)
    assert summary_partial["totals"]["estimated_cost_usd"] == pytest.approx(1.25)
    assert summary_partial["totals"]["cost_availability"] == "partial"

    custom_summary = summarize_run_usage(
        run_partial_cost,
        pricing={
            "openai/gpt-5": {"input": 2.0, "output": 4.0},
            "synthetic/unpriced": {"input": 10.0, "output": 20.0},
        },
    )
    assert custom_summary["totals"]["cost_availability"] == "estimated"
    assert custom_summary["totals"]["estimated_cost_usd"] == pytest.approx(
        2.0 + (100 * 10.0 + 50 * 20.0) / 1_000_000
    )


def test_pricing_table_validation_and_file_loading(tmp_path: Path) -> None:
    assert "anthropic/claude-sonnet-4-6" in DEFAULT_PRICING_USD_PER_1M
    assert "anthropic/claude-opus-4-6" in DEFAULT_PRICING_USD_PER_1M
    assert "google/gemini-2.5-pro" in DEFAULT_PRICING_USD_PER_1M
    assert "openai/gpt-5" in DEFAULT_PRICING_USD_PER_1M

    pricing_file = tmp_path / "pricing.json"
    pricing_file.write_text(
        json.dumps(
            {
                "pricing_source": "custom",
                "models": {
                    "synthetic/m1": {"input_per_1m": 1.5, "output_per_1m": 6.0},
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_pricing_table(pricing_file)
    assert loaded == {"synthetic/m1": {"input": 1.5, "output": 6.0}}

    for bad in (
        [],
        {"": {"input": 1, "output": 2}},
        {"synthetic/m": {"input": -1, "output": 2}},
        {"synthetic/m": {"input": True, "output": 2}},
        {"synthetic/m": {"input": float("nan"), "output": 2}},
        {"synthetic/m": {"input": 1, "output": 2, "extra": 3}},
        {"synthetic/m": {"input": 1}},
    ):
        with pytest.raises(ValueError):
            validate_pricing_table(bad)

    dup_file = tmp_path / "dup.json"
    dup_file.write_text('{"openai/gpt-5": {"input": 1, "output": 2}, "openai/gpt-5": {"input": 3, "output": 4}}')
    with pytest.raises(ValueError, match="duplicate"):
        load_pricing_table(dup_file)

    secret_file = tmp_path / "secrets.json"
    secret_file.write_text('{"openai/gpt-5": {"input": 1, "output": 2}}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_pricing_table(secret_file)


def test_aggregate_usage_across_runs_and_never_leaks_credentials(tmp_path: Path) -> None:
    run1 = _write_state(
        tmp_path / "run-1",
        {
            "run_id": "r1",
            "status": "complete",
            "configuration": {"api_key": "sk-secret-value-123"},
            "operations": {
                "brief": {
                    "role": "coordinator",
                    "status": "done",
                    "model": "openai/gpt-5",
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
                    "duration_ms": 150,
                },
                "advocate": {
                    "role": "advocate",
                    "status": "done",
                    "model": "openai/gpt-5",
                    "usage": {"prompt_tokens": 500, "completion_tokens": 100},
                    "duration_ms": 250,
                },
            },
        },
    )
    run2 = _write_state(
        tmp_path / "run-2",
        {
            "run_id": "r2",
            "status": "blocked",
            "operations": {
                "brief": {
                    "role": "coordinator",
                    "status": "done",
                    "model": "openai/gpt-5",
                    "usage": {"prompt_tokens": 2000, "completion_tokens": 400},
                    "duration_ms": 300,
                },
                "explainer": {
                    "role": "explainer",
                    "status": "unknown",
                    "error_detail": "Bearer sk-secret-value-999",
                },
            },
        },
    )

    agg = aggregate_usage([run1, run2])
    assert agg["run_count"] == 2
    assert agg["is_estimate"] is True
    assert len(agg["runs"]) == 2
    assert agg["runs"][0]["totals"]["cost_availability"] == "estimated"
    assert agg["runs"][1]["totals"]["cost_availability"] == "partial"

    totals = agg["totals"]
    assert totals["calls_total"] == 4
    assert totals["calls_done"] == 3
    assert totals["calls_incomplete"] == 1
    assert totals["input_tokens"] == 3500
    assert totals["output_tokens"] == 700
    assert totals["total_tokens"] == 4200
    assert totals["total_duration_ms"] == 700
    assert totals["usage_availability"] == "partial"
    assert totals["latency_availability"] == "partial"
    assert totals["cost_availability"] == "partial"
    assert totals["estimated_cost_usd"] == pytest.approx((3500 * 1.25 + 700 * 10.0) / 1_000_000)

    assert agg["by_role"]["coordinator"]["calls_total"] == 2
    assert agg["by_kind"]["helper"]["calls_total"] == 2

    serialized = json.dumps(agg)
    assert "sk-secret" not in serialized
    assert "Bearer" not in serialized
