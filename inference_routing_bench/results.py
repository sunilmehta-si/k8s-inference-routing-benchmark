"""One result file per router run: what was replayed, against what, and what came back.

A result names its trace by fingerprint and its cluster by the pinned versions and model-server settings, so two
results can only be compared when they replayed the same requests against the same servers.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .client import Result
from .metrics import by_kind, summarize

SCHEMA = 1
# What report, compare and chart read from every result; the other sections may be absent (an older result) or null.
READ = ("trace.name", "trace.fingerprint", "trace.requests", "summary.ttft_ms.p50", "summary.ttft_ms.p95", "summary.ttft_ms.p99",
        "summary.e2e_ms.p95", "summary.tpot_ms.p50", "summary.goodput", "summary.errors", "summary.ttft_slo_ms",
        "summary.throughput.output_tokens_per_s", "summary.client.kept_up")


class ResultsError(ValueError):
    pass


def build(mode: str, trace_name: str, trace_fingerprint: str, results: list[Result], pods: dict | None,
          cluster: dict | None = None, ttft_slo_s: float = 1.0, description: str = "", repeat: int = 1,
          speedup: float | None = None) -> dict:
    return {
        "schema": SCHEMA,
        "tool_version": __version__,
        "mode": mode,
        "repeat": repeat,
        # how many times faster than the trace the client replayed: a different rate is a different experiment
        "replay": {"speedup": speedup} if speedup is not None else {},
        "description": description,
        "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trace": {"name": trace_name, "fingerprint": trace_fingerprint, "requests": len(results)},
        "cluster": cluster or {},
        "summary": summarize(results, ttft_slo_s),
        "by_kind": by_kind(results, ttft_slo_s),
        "pods": pods,
    }


def save(run: dict, path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(run, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load(path: str | Path) -> dict:
    try:
        run = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ResultsError(f"{path}: not JSON: {exc}") from exc
    # Any JSON parses: a list or null has no .get, and a section that is not an object fails wherever it is first read.
    if not isinstance(run, dict):
        kind = {list: "list", str: "string", type(None): "null", bool: "boolean"}.get(type(run), "number")
        raise ResultsError(f"{path}: not a result: a JSON {kind}, not an object")
    if run.get("schema") != SCHEMA:
        raise ResultsError(f"{path}: result schema {run.get('schema')!r}, this version reads {SCHEMA}")
    for key in ("mode", "trace", "summary", "by_kind"):
        if key not in run:
            raise ResultsError(f"{path}: missing '{key}'")
    for key in ("trace", "summary", "by_kind"):
        if not isinstance(run[key], dict):
            raise ResultsError(f"{path}: '{key}' is not an object")
    for key in ("cluster", "pods", "replay"):
        if not isinstance(run.get(key) or {}, dict):
            raise ResultsError(f"{path}: '{key}' is not an object")
    for field in (*READ, *(f"by_kind.{kind}.ttft_ms.p95" for kind in run["by_kind"])):
        value = run
        for key in field.split("."):
            if not isinstance(value, dict) or key not in value:
                raise ResultsError(f"{path}: missing '{field}'")
            value = value[key]
    return run


def comparable(runs: list[dict]) -> None:
    """Refuse to put results side by side unless they replayed the same trace against the same servers."""
    if not runs:
        raise ResultsError("no results to compare")
    fingerprints = {r["trace"]["fingerprint"] for r in runs}
    if len(fingerprints) > 1:
        raise ResultsError("the results replayed different traces: " + ", ".join(sorted(f"{r['mode']}={r['trace']['fingerprint'][:19]}" for r in runs)))
    servers = {json.dumps((r.get("cluster") or {}).get("model_server", {}), sort_keys=True) for r in runs}
    if len(servers) > 1:
        raise ResultsError("the results ran against differently configured model servers")
    speedups = {(r.get("replay") or {}).get("speedup") for r in runs} - {None}     # results from before 0.6.0 record none
    if len(speedups) > 1:
        raise ResultsError("the results replayed the trace at different rates: " + ", ".join(f"{s}x" for s in sorted(speedups)))
    # Goodput is the share within the TTFT objective, and the report states one objective for all columns: runs scored
    # against different objectives put different measures side by side under one heading.
    objectives = {r["summary"].get("ttft_slo_ms") for r in runs}
    if len(objectives) > 1:
        raise ResultsError("the results were scored against different TTFT objectives: "
                           + ", ".join(f"{o} ms" for o in sorted(objectives, key=str)))
    # The routers compared are scoring configurations of one llm-d Router release; another release is another router.
    # Written down by whoever ran it (--cluster), a release may be an object rather than a name.
    releases = {v if isinstance(v, str) else json.dumps(v, sort_keys=True) for r in runs if (v := (r.get("cluster") or {}).get("router")) is not None}
    if len(releases) > 1:
        raise ResultsError("the results ran different llm-d Router releases: " + ", ".join(sorted(releases)))
    keys = [(r["mode"], r.get("repeat", 1)) for r in runs]
    if len(set(keys)) != len(keys):
        raise ResultsError("more than one result for the same router and repeat: " + ", ".join(f"{m}#{n}" for m, n in keys))


def by_mode(runs: list[dict]) -> list[tuple[str, list[dict]]]:
    """Runs grouped by router, routers in the order first seen, repeats in repeat order."""
    groups: dict[str, list[dict]] = {}
    for r in runs:
        groups.setdefault(r["mode"], []).append(r)
    return [(mode, sorted(rs, key=lambda r: r.get("repeat", 1))) for mode, rs in groups.items()]
