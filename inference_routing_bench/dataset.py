"""Turn a cluster run's comparison artifact into a committed dataset: results/<name>/ with the result files, the
report and the chart, in a stated router order, exactly as the dataset tests expect to regenerate them.

Every dataset so far was assembled by hand (copy the files, set the run URL, run report and chart in the right order),
and twice the hand version disagreed with the tests on order or title. This is that procedure, once.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from .chart import svg
from .report import markdown
from .results import ResultsError, comparable, load, save


def assemble(source: Path, dest: Path, modes: list[str], title: str, report_title: str | None = None,
             run_url: str | None = None, repeats: int = 8) -> list[dict]:
    """Copy each mode's `<mode>-rN.json` from source into dest, in the given order, and write README.md and chart.svg.

    `run_url` is written into each result when given, for artifacts from before the workflow stamped it. Every mode
    must have exactly `repeats` runs, and the runs must be comparable (same trace, same servers); a missing or odd
    file is an error before anything is written."""
    runs = []
    for mode in modes:
        # Matched whole, not globbed: `prefix-r*.json` also takes prefix-running-r1.json, a run of another router, and
        # a name that does not end in a number (prefix-rerun.json) was a bare "invalid literal for int()".
        name = re.compile(re.escape(mode) + r"-r(\d+)\.json")
        numbered = [(int(m.group(1)), p) for p in (source.iterdir() if source.is_dir() else ()) if (m := name.fullmatch(p.name))]
        if len(numbered) != repeats:
            raise ResultsError(f"{mode}: {len(numbered)} result files in {source}, expected {repeats}")
        for number, f in sorted(numbered):
            run = load(f)
            if run["mode"] != mode:
                raise ResultsError(f"{f}: holds a run of {run['mode']!r}, not {mode!r}")
            # The copy is named after the repeat, and compare pairs runs by it: a file renamed without its content (or
            # the other way round) landed under another number. A result without one is repeat 1, as everywhere else.
            if run.get("repeat", 1) != number:
                raise ResultsError(f"{f}: holds repeat {run.get('repeat', 1)!r}, not {number}")
            run["repeat"] = number
            if run_url:
                run["run_url"] = run_url
            if not run.get("run_url"):
                raise ResultsError(f"{f}: no run_url; pass --run-url for an artifact the workflow did not stamp")
            runs.append(run)
    comparable(runs)
    # Re-assembling into an existing dataset with fewer routers or repeats left the old files beside the new report:
    # results that no README column or test covers, and that `irb report results/<name>/*.json` would mix back in.
    writing = {f"{run['mode']}-r{run['repeat']}.json" for run in runs}
    stale = sorted(p.name for p in dest.glob("*.json") if p.name not in writing) if dest.is_dir() else []
    if stale:
        raise ResultsError(f"{dest} holds results this dataset would not replace: {', '.join(stale)}; remove them first")
    dest.mkdir(parents=True, exist_ok=True)
    for run in runs:
        save(run, dest / f"{run['mode']}-r{run['repeat']}.json")
    (dest / "README.md").write_text(markdown(runs, report_title or f"{dest.name} ({runs[0]['trace']['name']})"), encoding="utf-8")
    (dest / "chart.svg").write_text(svg(runs, title), encoding="utf-8")
    return runs
