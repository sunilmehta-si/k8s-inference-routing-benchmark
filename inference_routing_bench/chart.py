"""A dependency-free SVG of the headline: TTFT p50 and p95 per router, with the prefix-cache hit rate and the load
balance beside it, so the trade the prefix routers make (hits up, spread down) is visible in one row.
With repeats, the bars are medians and a whisker spans the p95 range."""
from __future__ import annotations

import statistics
from html import escape

from .results import by_mode, comparable

W, ROW, LEFT, BAR_W, SIDE = 900, 44, 150, 380, 120
P50, P95, HIT, BAL = "#2563eb", "#93c5fd", "#059669", "#d97706"
HITS_X = LEFT + BAR_W + 40
BAL_X = HITS_X + SIDE + 60
CHAR_W, LABEL_GAP = 7.5, 6      # about what a character of a "p50 / p95" label takes at this size; its gap on either side


def _median(runs: list[dict], get) -> float | None:
    values = [v for v in (get(r) for r in runs) if v is not None]
    return statistics.median(values) if values else None


def _label(runs: list[dict], p95s: list[float]) -> str:
    """A row's "p50 / p95": the medians of the runs that answered."""
    return f'{_median(runs, lambda r: r["summary"]["ttft_ms"]["p50"]) or 0:,.0f} / {statistics.median(p95s):,.0f}'


def svg(runs: list[dict], title: str) -> str:
    comparable(runs)
    groups = by_mode(runs)
    p95_max = max((r["summary"]["ttft_ms"]["p95"] or 0) for r in runs)
    scale = BAR_W / (p95_max or 1)
    # A row's label starts where its whisker ends, and the longest whisker ends where the bars' room does: that label
    # ran on under the hits bar, drawn after it, so the p95 of the router with the worst tail could not be read. The
    # bars are scaled down until every row's label ends before that column.
    for _, rs in groups:
        p95s = [v for v in (r["summary"]["ttft_ms"]["p95"] for r in rs) if v is not None]
        if p95s and max(p95s) > 0:
            label = _label(rs, p95s)
            scale = min(scale, (HITS_X - LEFT - 2 * LABEL_GAP - CHAR_W * len(label)) / max(p95s))
    height = 70 + ROW * len(groups) + 40
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{height}" viewBox="0 0 {W} {height}" '
           f'font-family="Inter, Helvetica, Arial, sans-serif" font-size="13">',
           '<rect width="100%" height="100%" fill="#ffffff"/>',
           f'<text x="16" y="26" font-size="15" font-weight="700" fill="#0f172a">{escape(title)}</text>',
           f'<text x="{LEFT}" y="50" fill="#475569">Time to first token (ms): p50 dark, p95 light</text>',
           f'<text x="{HITS_X}" y="50" fill="#475569">Prefix-cache hits</text>',
           f'<text x="{BAL_X}" y="50" fill="#475569">Load balance</text>']
    for i, (mode, rs) in enumerate(groups):
        y = 66 + i * ROW
        # A run with no answered request has no TTFT. Drawn as 0 it was the shortest bar, the router that answered
        # nothing looking fastest; the bars are drawn from the runs that have one, and a router with none says so.
        p95s = [v for v in (r["summary"]["ttft_ms"]["p95"] for r in rs) if v is not None]
        hit = _median(rs, lambda r: (r.get("pods") or {}).get("prefix_cache_hit_rate"))
        balance = _median(rs, lambda r: (r.get("pods") or {}).get("balance"))
        out += [f'<text x="16" y="{y + 18}" fill="#0f172a">{escape(mode)}</text>']
        if not p95s:
            out += [f'<text x="{LEFT}" y="{y + 19}" fill="#b91c1c">no request answered</text>']
        else:
            p50 = _median(rs, lambda r: r["summary"]["ttft_ms"]["p50"]) or 0
            p95 = statistics.median(p95s)
            label_x = LEFT + max(p95s) * scale + LABEL_GAP
            out += [f'<rect x="{LEFT}" y="{y + 4}" width="{p95 * scale:.1f}" height="20" rx="3" fill="{P95}"/>',
                    f'<rect x="{LEFT}" y="{y + 4}" width="{p50 * scale:.1f}" height="20" rx="3" fill="{P50}"/>']
            if len(p95s) > 1:
                out += [f'<line x1="{LEFT + min(p95s) * scale:.1f}" y1="{y + 14}" x2="{LEFT + max(p95s) * scale:.1f}" y2="{y + 14}" '
                        f'stroke="#1e3a8a" stroke-width="2"/>']
            out += [f'<text x="{label_x:.1f}" y="{y + 19}" fill="#334155">{_label(rs, p95s)}</text>']
        if hit is not None:
            out += [f'<rect x="{HITS_X}" y="{y + 4}" width="{hit * SIDE:.1f}" height="20" rx="3" fill="{HIT}"/>',
                    f'<text x="{HITS_X + 6 + hit * SIDE:.1f}" y="{y + 19}" fill="#334155">{hit * 100:.0f}%</text>']
        if balance is not None:
            out += [f'<rect x="{BAL_X}" y="{y + 4}" width="{balance * SIDE:.1f}" height="20" rx="3" fill="{BAL}"/>',
                    f'<text x="{BAL_X + 6 + balance * SIDE:.1f}" y="{y + 19}" fill="#334155">{balance:.2f}</text>']
    n = sorted({len(rs) for _, rs in groups})
    runs_note = "" if n == [1] else f", median of {'/'.join(map(str, n))} runs per router (whisker: p95 range)"
    out += [f'<text x="16" y="{height - 14}" fill="#64748b">{escape(runs[0]["trace"]["name"])}, '
            f'{runs[0]["trace"]["requests"]:,} requests, same trace for every router{runs_note}</text>', "</svg>"]
    return "\n".join(out) + "\n"
