"""Read-only usage, latency, and estimated cost analysis for saved council runs.

Pure standard-library analysis (using existing local-path safety helpers) over
``state.json`` and optional sibling ``<operation>.json`` response files inside
``run_dir``. Missing metrics are reported as ``None`` (never invented as ``0``),
costs are always marked as estimates, and credentials, prompts, replies, and
raw HTTP/SDK diagnostics are never read or returned.
"""

from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Sequence
from pathlib import Path

from .config import ConfigurationError, _read_text_file, backend_of
from .ledger import _local_file
from .source_pack import _absolute_path

_MAX_STATE_BYTES = 16 * 1024 * 1024
_MAX_OP_BYTES = 16 * 1024 * 1024
_VALID_STATUSES = frozenset({"done", "unknown", "started", "rejected"})

DEFAULT_PRICING_SOURCE = "built-in default estimate (USD per 1M tokens); verify against provider billing"

DEFAULT_PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    "anthropic/claude-sonnet-4-6": {
        "input": 3.00,
        "output": 15.00,
        "cache_read_input": 0.30,
        "cache_creation_input": 3.75,
    },
    "anthropic/claude-opus-4-6": {
        "input": 5.00,
        "output": 25.00,
        "cache_read_input": 0.50,
        "cache_creation_input": 6.25,
    },
    "google/gemini-2.5-pro": {
        "input": 1.25,
        "output": 10.00,
    },
    "openai/gpt-5": {
        "input": 1.25,
        "output": 10.00,
    },
}

_INPUT_RATE_KEYS = ("input", "input_per_1m", "input_usd_per_1m")
_OUTPUT_RATE_KEYS = ("output", "output_per_1m", "output_usd_per_1m")
_CACHE_READ_RATE_KEYS = ("cache_read_input", "cache_read_per_1m", "cache_read")
_CACHE_CREATION_RATE_KEYS = ("cache_creation_input", "cache_creation_per_1m", "cache_creation")
_ALLOWED_RATE_KEYS = frozenset(
    (*_INPUT_RATE_KEYS, *_OUTPUT_RATE_KEYS, *_CACHE_READ_RATE_KEYS, *_CACHE_CREATION_RATE_KEYS)
)


def _non_neg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return int(value)


def _non_neg_rate(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a non-negative finite number")  # noqa: TRY004
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{label} must be a non-negative finite number")
    return number


def _pick_rate(entry: dict, keys: tuple[str, ...], label: str, *, required: bool) -> float | None:
    found = [(key, _non_neg_rate(entry[key], f"{label}.{key}")) for key in keys if key in entry]
    if not found:
        if required:
            raise ValueError(f"{label} must specify {keys[0]} rate")
        return None
    values = {val for _, val in found}
    if len(values) > 1:
        raise ValueError(f"{label} has conflicting rate keys: {', '.join(k for k, _ in found)}")
    return found[0][1]


def validate_pricing_table(pricing: object) -> dict[str, dict[str, float]]:
    """Validate and normalize a ``{model: {input, output, ...}}`` USD-per-1M pricing table."""
    if not isinstance(pricing, dict):
        raise ValueError("Pricing table must be a JSON object keyed by model identifier")  # noqa: TRY004
    normalized: dict[str, dict[str, float]] = {}
    for model, raw_entry in pricing.items():
        if (
            not isinstance(model, str)
            or not model
            or any(char.isspace() or ord(char) < 32 for char in model)
        ):
            raise ValueError("Pricing table keys must be non-empty model identifier strings")
        if not isinstance(raw_entry, dict):
            raise ValueError(f"Pricing entry for {model!r} must be an object")  # noqa: TRY004
        unknown = [key for key in raw_entry if not isinstance(key, str) or key not in _ALLOWED_RATE_KEYS]
        if unknown:
            raise ValueError(f"Pricing entry for {model!r} has unknown keys: {', '.join(map(str, unknown))}")
        input_rate = _pick_rate(raw_entry, _INPUT_RATE_KEYS, model, required=True)
        output_rate = _pick_rate(raw_entry, _OUTPUT_RATE_KEYS, model, required=True)
        assert input_rate is not None and output_rate is not None
        entry: dict[str, float] = {
            "input": input_rate,
            "output": output_rate,
        }
        cache_read = _pick_rate(raw_entry, _CACHE_READ_RATE_KEYS, model, required=False)
        if cache_read is not None:
            entry["cache_read_input"] = cache_read
        cache_creation = _pick_rate(raw_entry, _CACHE_CREATION_RATE_KEYS, model, required=False)
        if cache_creation is not None:
            entry["cache_creation_input"] = cache_creation
        normalized[model] = entry
    return normalized


def _no_dup_json_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Pricing file contains duplicate JSON key {key!r}")
        result[key] = value
    return result


def load_pricing_table(path: Path) -> dict[str, dict[str, float]]:
    """Safely load and validate a custom USD-per-1M pricing JSON file."""
    try:
        text = _read_text_file(Path(path), "Pricing file")
    except ConfigurationError as exc:
        raise ValueError(str(exc)) from exc
    try:
        parsed = json.loads(text, object_pairs_hook=_no_dup_json_object)
    except json.JSONDecodeError as exc:
        raise ValueError("Pricing file must contain valid JSON") from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("models"), dict) and set(parsed) <= {
        "models",
        "pricing_source",
        "currency",
        "unit",
    }:
        parsed = parsed["models"]
    return validate_pricing_table(parsed)


def _read_regular_json(path: Path, max_bytes: int, label: str) -> dict:
    before = path.lstat()
    if getattr(before, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise ValueError(f"{label} must not be a symbolic link or reparse point")
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise ValueError(f"{label} must be a regular, non-symlink file")
    if before.st_size > max_bytes:
        raise ValueError(f"{label} exceeds maximum readable size")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError(f"{label} changed during read")
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds maximum readable size")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{label} is not valid UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object")  # noqa: TRY004
    return data


def _load_state(run_dir: Path) -> dict:
    resolved_dir = _absolute_path(run_dir)
    state_path = _local_file(resolved_dir, "state.json", ".json")
    if not state_path.exists():
        raise ValueError(f"state.json not found in {run_dir}")
    return _read_regular_json(state_path, _MAX_STATE_BYTES, "state.json")


def _safe_op_json_path(run_dir: Path, name: str) -> Path:
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or ":" in name
        or "\x00" in name
        or any(ord(char) < 32 for char in name)
    ):
        raise ValueError("Invalid operation filename")
    resolved_dir = _absolute_path(run_dir)
    target = _local_file(resolved_dir, f"{name}.json", ".json")
    if target.parent != resolved_dir:
        raise ValueError("Operation file escaped run_dir")
    return target


def _read_operation_duration_ms(run_dir: Path, name: str) -> int | None:
    try:
        target = _safe_op_json_path(run_dir, name)
        if not target.exists():
            return None
        data = _read_regular_json(target, _MAX_OP_BYTES, f"{name}.json")
    except (ValueError, OSError):
        return None
    return _non_neg_int(data.get("duration_ms"))


def _classify_operation(name: str) -> str:
    if name == "brief":
        return "preflight"
    if name.startswith("follow-up-"):
        return "follow_up"
    if name in {"intake", "advocate", "explainer"} or name.startswith("intake-"):
        return "helper"
    if name.startswith("iteration-"):
        return "council"
    return "other"


def _normalize_tokens(usage: object) -> dict[str, object]:
    """Normalize provider token usage dicts without inventing missing counts."""
    if not isinstance(usage, dict) or not usage:
        return {
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cache_read_input_tokens": None,
            "cache_creation_input_tokens": None,
            "cache_additive": False,
            "usage_status": "unavailable",
        }

    # Anthropic/Responses/Amp use input_tokens/output_tokens; OpenAI/compat use prompt_tokens/completion_tokens;
    # Gemini native usageMetadata uses promptTokenCount/candidatesTokenCount/totalTokenCount.
    input_tokens = next(
        (
            val
            for key in ("input_tokens", "prompt_tokens", "promptTokenCount", "inputTokens")
            if (val := _non_neg_int(usage.get(key))) is not None
        ),
        None,
    )
    output_tokens = next(
        (
            val
            for key in ("output_tokens", "completion_tokens", "candidatesTokenCount", "outputTokens")
            if (val := _non_neg_int(usage.get(key))) is not None
        ),
        None,
    )
    explicit_total = next(
        (
            val
            for key in ("total_tokens", "totalTokenCount", "totalTokens")
            if (val := _non_neg_int(usage.get(key))) is not None
        ),
        None,
    )

    cache_read = next(
        (
            val
            for key in (
                "cache_read_input_tokens",
                "cached_tokens",
                "cachedContentTokenCount",
                "cacheReadInputTokens",
            )
            if (val := _non_neg_int(usage.get(key))) is not None
        ),
        None,
    )
    if cache_read is None:
        for details_key in ("prompt_tokens_details", "input_tokens_details"):
            details = usage.get(details_key)
            if isinstance(details, dict):
                val = _non_neg_int(details.get("cached_tokens"))
                if val is not None:
                    cache_read = val
                    break

    cache_creation = next(
        (
            val
            for key in ("cache_creation_input_tokens", "cacheCreationInputTokens")
            if (val := _non_neg_int(usage.get(key))) is not None
        ),
        None,
    )

    total_tokens = explicit_total
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens

    # Anthropic's input_tokens excludes cache_read_input_tokens and cache_creation_input_tokens;
    # OpenAI's prompt_tokens already includes cached_tokens.
    cache_additive = "input_tokens" in usage or "inputTokens" in usage

    if input_tokens is not None and output_tokens is not None:
        usage_status = "available"
    elif any(
        val is not None for val in (input_tokens, output_tokens, total_tokens, cache_read, cache_creation)
    ):
        usage_status = "partial"
    else:
        usage_status = "unavailable"

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_creation,
        "cache_additive": cache_additive,
        "usage_status": usage_status,
    }


def _lookup_pricing(model: str | None, pricing_table: dict[str, dict[str, float]]) -> dict[str, float] | None:
    if not model:
        return None
    if model in pricing_table:
        return pricing_table[model]
    if "/" not in model:
        matches = [rates for key, rates in pricing_table.items() if key.split("/", 1)[-1] == model]
        if len(matches) == 1:
            return matches[0]
    return None


def _estimate_operation_cost(
    model: str | None,
    tokens: dict[str, object],
    pricing_table: dict[str, dict[str, float]],
) -> float | None:
    rates = _lookup_pricing(model, pricing_table)
    input_tokens = tokens["input_tokens"]
    output_tokens = tokens["output_tokens"]
    if rates is None or not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
        return None
    cost = (input_tokens * rates["input"] + output_tokens * rates["output"]) / 1_000_000
    if tokens["cache_additive"]:
        cache_read = tokens["cache_read_input_tokens"]
        if isinstance(cache_read, int) and cache_read > 0:
            rate = rates.get("cache_read_input", rates["input"])
            cost += (cache_read * rate) / 1_000_000
        cache_creation = tokens["cache_creation_input_tokens"]
        if isinstance(cache_creation, int) and cache_creation > 0:
            rate = rates.get("cache_creation_input", rates["input"])
            cost += (cache_creation * rate) / 1_000_000
    return round(cost, 8)


def _sum_optional_ints(values: list[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _summarize_group(
    records: list[dict],
    *,
    extra_incomplete: bool = False,
    include_models: bool = True,
) -> dict:
    calls_total = len(records)
    calls_done = sum(1 for r in records if r["status"] == "done")
    calls_incomplete = calls_total - calls_done

    input_tokens = _sum_optional_ints([r["input_tokens"] for r in records])
    output_tokens = _sum_optional_ints([r["output_tokens"] for r in records])
    total_tokens = _sum_optional_ints([r["total_tokens"] for r in records])
    cache_read = _sum_optional_ints([r["cache_read_input_tokens"] for r in records])
    cache_creation = _sum_optional_ints([r["cache_creation_input_tokens"] for r in records])

    available_usage_count = sum(1 for r in records if r["usage_status"] == "available")
    any_usage_count = sum(1 for r in records if r["usage_status"] != "unavailable")
    if calls_total == 0 or any_usage_count == 0:
        usage_availability = "unavailable"
    elif available_usage_count == calls_total and calls_incomplete == 0 and not extra_incomplete:
        usage_availability = "complete"
    else:
        usage_availability = "partial"

    total_duration_ms = _sum_optional_ints([r["duration_ms"] for r in records])
    latency_count = sum(1 for r in records if r["latency_status"] == "available")
    if calls_total == 0 or latency_count == 0:
        latency_availability = "unavailable"
    elif latency_count == calls_total and calls_incomplete == 0 and not extra_incomplete:
        latency_availability = "complete"
    else:
        latency_availability = "partial"

    # Calls made through a sign-in backend are billed by that account, not per token here:
    # they are counted apart and never priced as $0.
    subscription_calls = sum(1 for r in records if r["cost_status"] == "subscription")
    costs = [r["estimated_cost_usd"] for r in records if r["estimated_cost_usd"] is not None]
    if calls_total and subscription_calls == calls_total:
        estimated_cost_usd = None
        cost_availability = "subscription"
    elif calls_total == 0 or not costs:
        estimated_cost_usd = None
        cost_availability = "unavailable"
    else:
        estimated_cost_usd = round(sum(costs), 8)
        if len(costs) == calls_total - subscription_calls and calls_incomplete == 0 and not extra_incomplete:
            cost_availability = "estimated"
        else:
            cost_availability = "partial"

    summary: dict = {
        "calls_total": calls_total,
        "calls_done": calls_done,
        "calls_incomplete": calls_incomplete,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_creation,
        "usage_availability": usage_availability,
        "total_duration_ms": total_duration_ms,
        "latency_availability": latency_availability,
        "estimated_cost_usd": estimated_cost_usd,
        "cost_availability": cost_availability,
        "subscription_calls": subscription_calls,
        "is_estimate": True,
    }
    if include_models:
        summary["models"] = sorted({r["model"] for r in records if isinstance(r["model"], str) and r["model"]})
    return summary


def summarize_run_usage(
    run_dir: Path,
    state: dict | None = None,
    *,
    pricing: dict | None = None,
) -> dict:
    """Compute read-only per-operation, per-role, and total usage, latency, and estimated cost."""
    run_path = Path(run_dir)
    if pricing is None:
        pricing_table = DEFAULT_PRICING_USD_PER_1M
        pricing_source = DEFAULT_PRICING_SOURCE
    else:
        pricing_table = validate_pricing_table(pricing)
        pricing_source = "custom override (USD per 1M tokens)"

    if state is None:
        loaded_state = _load_state(run_path)
    else:
        if not isinstance(state, dict):
            raise ValueError("state must be a dictionary")
        loaded_state = state

    raw_operations = loaded_state.get("operations")
    operations_map = raw_operations if isinstance(raw_operations, dict) else {}

    diagnostic_turns = loaded_state.get("diagnostic_turns")
    diagnostic_turns_count = len(diagnostic_turns) if isinstance(diagnostic_turns, list) else 0
    recovery_attempts = loaded_state.get("recovery_attempts")
    recovery_attempts_count = len(recovery_attempts) if isinstance(recovery_attempts, list) else 0
    extra_incomplete = diagnostic_turns_count > 0

    records: list[dict] = []
    for op_name, raw_op in operations_map.items():
        name = str(op_name)
        op = raw_op if isinstance(raw_op, dict) else {}
        role_val = op.get("role")
        role = role_val.strip() if isinstance(role_val, str) and role_val.strip() else "unknown"
        model_val = op.get("model")
        model = model_val.strip() if isinstance(model_val, str) and model_val.strip() else None
        raw_status = op.get("status")
        status = raw_status if isinstance(raw_status, str) and raw_status in _VALID_STATUSES else "unknown"
        kind = _classify_operation(name)

        tokens = _normalize_tokens(op.get("usage"))
        duration_ms = _non_neg_int(op.get("duration_ms"))
        if duration_ms is None:
            duration_ms = _read_operation_duration_ms(run_path, name)

        subscription = model is not None and backend_of(model) != "api"
        estimated_cost = None if subscription else _estimate_operation_cost(model, tokens, pricing_table)
        cost_status = "subscription" if subscription else "estimated" if estimated_cost is not None else "unavailable"

        records.append(
            {
                "name": name,
                "role": role,
                "model": model,
                "status": status,
                "kind": kind,
                "input_tokens": tokens["input_tokens"],
                "output_tokens": tokens["output_tokens"],
                "total_tokens": tokens["total_tokens"],
                "cache_read_input_tokens": tokens["cache_read_input_tokens"],
                "cache_creation_input_tokens": tokens["cache_creation_input_tokens"],
                "usage_status": tokens["usage_status"],
                "duration_ms": duration_ms,
                "latency_status": "available" if duration_ms is not None else "unavailable",
                "estimated_cost_usd": estimated_cost,
                "cost_status": cost_status,
                "is_estimate": True,
            }
        )

    by_role_records: dict[str, list[dict]] = {}
    by_kind_records: dict[str, list[dict]] = {}
    for record in records:
        by_role_records.setdefault(record["role"], []).append(record)
        by_kind_records.setdefault(record["kind"], []).append(record)

    by_role = {
        role: _summarize_group(group, extra_incomplete=False, include_models=True)
        for role, group in by_role_records.items()
    }
    by_kind = {
        kind: _summarize_group(group, extra_incomplete=False, include_models=True)
        for kind, group in by_kind_records.items()
    }

    totals = _summarize_group(records, extra_incomplete=extra_incomplete, include_models=False)
    totals["incomplete_operations"] = [r["name"] for r in records if r["status"] != "done"]
    totals["diagnostic_turns"] = diagnostic_turns_count
    totals["recovery_attempts"] = recovery_attempts_count

    run_id = loaded_state.get("run_id")
    run_status = loaded_state.get("status")
    return {
        "run_dir": str(run_path),
        "run_id": run_id if isinstance(run_id, str) and run_id else None,
        "status": run_status if isinstance(run_status, str) and run_status else None,
        "pricing_source": pricing_source,
        "is_estimate": True,
        "operations": records,
        "by_role": by_role,
        "by_kind": by_kind,
        "totals": totals,
    }


def _combine_availability(values: list[str], *, complete_value: str) -> str:
    if not values or all(value == "unavailable" for value in values):
        return "unavailable"
    if all(value == complete_value for value in values):
        return complete_value
    return "partial"


def aggregate_usage(
    run_dirs: Sequence[Path],
    *,
    pricing: dict | None = None,
) -> dict:
    """Aggregate usage, latency, and estimated cost summaries across multiple runs."""
    if pricing is None:
        validated_pricing = None
        pricing_source = DEFAULT_PRICING_SOURCE
    else:
        validated_pricing = validate_pricing_table(pricing)
        pricing_source = "custom override (USD per 1M tokens)"

    runs = [summarize_run_usage(Path(run_dir), pricing=validated_pricing) for run_dir in run_dirs]
    all_records = [record for run in runs for record in run["operations"]]

    by_role_records: dict[str, list[dict]] = {}
    by_kind_records: dict[str, list[dict]] = {}
    for record in all_records:
        by_role_records.setdefault(record["role"], []).append(record)
        by_kind_records.setdefault(record["kind"], []).append(record)

    by_role = {
        role: _summarize_group(group, extra_incomplete=False, include_models=True)
        for role, group in by_role_records.items()
    }
    by_kind = {
        kind: _summarize_group(group, extra_incomplete=False, include_models=True)
        for kind, group in by_kind_records.items()
    }

    run_totals = [run["totals"] for run in runs]
    costs = [t["estimated_cost_usd"] for t in run_totals if t["estimated_cost_usd"] is not None]
    totals = {
        "run_count": len(runs),
        "calls_total": sum(t["calls_total"] for t in run_totals),
        "calls_done": sum(t["calls_done"] for t in run_totals),
        "calls_incomplete": sum(t["calls_incomplete"] for t in run_totals),
        "diagnostic_turns": sum(t["diagnostic_turns"] for t in run_totals),
        "recovery_attempts": sum(t["recovery_attempts"] for t in run_totals),
        "input_tokens": _sum_optional_ints([t["input_tokens"] for t in run_totals]),
        "output_tokens": _sum_optional_ints([t["output_tokens"] for t in run_totals]),
        "total_tokens": _sum_optional_ints([t["total_tokens"] for t in run_totals]),
        "cache_read_input_tokens": _sum_optional_ints([t["cache_read_input_tokens"] for t in run_totals]),
        "cache_creation_input_tokens": _sum_optional_ints([t["cache_creation_input_tokens"] for t in run_totals]),
        "usage_availability": _combine_availability(
            [t["usage_availability"] for t in run_totals],
            complete_value="complete",
        ),
        "total_duration_ms": _sum_optional_ints([t["total_duration_ms"] for t in run_totals]),
        "latency_availability": _combine_availability(
            [t["latency_availability"] for t in run_totals],
            complete_value="complete",
        ),
        "estimated_cost_usd": round(sum(costs), 8) if costs else None,
        "cost_availability": (
            "subscription"
            if run_totals and all(t["cost_availability"] == "subscription" for t in run_totals)
            else _combine_availability(
                [t["cost_availability"] for t in run_totals if t["cost_availability"] != "subscription"],
                complete_value="estimated",
            )
        ),
        "subscription_calls": sum(t.get("subscription_calls", 0) for t in run_totals),
        "is_estimate": True,
    }

    return {
        "run_count": len(runs),
        "pricing_source": pricing_source,
        "is_estimate": True,
        "runs": runs,
        "by_role": by_role,
        "by_kind": by_kind,
        "totals": totals,
    }
