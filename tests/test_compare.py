import unittest

from inference_routing_bench.compare import held, pairs
from inference_routing_bench.results import ResultsError


def run(mode, repeat, p50, hit=0.5, chat=None):
    return {
        "mode": mode, "repeat": repeat,
        "trace": {"name": "t", "fingerprint": "sha256:" + "0" * 64, "requests": 10},
        "cluster": {"model_server": {"image": "sim"}},
        "summary": {"ttft_ms": {"p50": p50, "p95": p50 * 4, "p99": p50 * 6}, "goodput": 0.99},
        "by_kind": {"chat": {"ttft_ms": {"p95": chat}}} if chat is not None else {},
        "pods": {"prefix_cache_hit_rate": hit, "balance": 0.9},
    }


class CompareTests(unittest.TestCase):
    def test_a_difference_holds_only_when_one_router_wins_every_shared_repeat(self):
        runs = [run("rr", 1, 120), run("rr", 2, 130), run("rr", 3, 110),
                run("pa", 1, 90), run("pa", 2, 95), run("pa", 3, 85),
                run("la", 1, 100), run("la", 2, 140), run("la", 3, 105)]
        p50 = {(p.a, p.b): p for p in pairs(runs) if p.metric == "TTFT p50"}
        self.assertEqual((p50["rr", "pa"].a_better, p50["rr", "pa"].b_better, p50["rr", "pa"].repeats), (0, 3, 3))
        self.assertEqual(p50["rr", "pa"].winner, "pa")
        self.assertIsNone(p50["rr", "la"].winner)                    # la won two of three: not every run
        self.assertEqual(p50["rr", "la"].b_better, 2)
        self.assertIn(("TTFT p50", "pa"), {(p.metric, p.winner) for p in held(runs)})

    def test_higher_is_better_metrics_and_ties(self):
        runs = [run("rr", 1, 100, hit=0.64), run("rr", 2, 100, hit=0.63),
                run("pa", 1, 100, hit=0.80), run("pa", 2, 100, hit=0.79)]
        by_metric = {p.metric: p for p in pairs(runs)}
        self.assertEqual(by_metric["Prefix-cache hit rate"].winner, "pa")
        self.assertEqual(by_metric["TTFT p50"].ties, 2)               # equal in both: nobody holds
        self.assertIsNone(by_metric["TTFT p50"].winner)

    def test_only_shared_repeats_count_and_one_run_proves_nothing(self):
        runs = [run("rr", 1, 120), run("rr", 2, 120), run("pa", 2, 90), run("pa", 5, 90)]
        pair = next(p for p in pairs(runs) if p.metric == "TTFT p50")
        self.assertEqual(pair.repeats, 1)                             # only repeat 2 is shared
        self.assertIsNone(pair.winner)

    def test_a_metric_a_run_lacks_is_skipped_for_that_repeat(self):
        runs = [run("rr", 1, 120, chat=300), run("rr", 2, 120), run("pa", 1, 90, chat=200), run("pa", 2, 90, chat=210)]
        chat = next(p for p in pairs(runs) if p.metric == "Chat TTFT p95")
        self.assertEqual(chat.repeats, 1)

    def test_a_run_that_answered_nothing_is_lost_not_skipped(self):
        # With no answered request a run has no TTFT, and its repeat was left out of the count: the router that failed the
        # whole third run was "better in 2 of 2" and its median held in every run both routers had.
        from inference_routing_bench.report import markdown
        down = run("rr", 3, 100, chat=400)
        down["summary"]["ttft_ms"] = {"p50": None, "p95": None, "p99": None}
        down["by_kind"]["chat"]["ttft_ms"]["p95"] = None
        runs = [run("rr", 1, 80, chat=300), run("rr", 2, 80, chat=300), down, *(run("pa", n, 90, chat=350) for n in (1, 2, 3))]
        by_metric = {p.metric: p for p in pairs(runs)}
        for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Chat TTFT p95"):
            with self.subTest(metric=metric):
                pair = by_metric[metric]
                self.assertEqual((pair.a_better, pair.b_better, pair.repeats, pair.winner), (2, 1, 3, None))
        self.assertEqual(by_metric["RAG TTFT p95"].repeats, 0)         # no such traffic in the trace: nothing to compare
        both = [down, {**down, "mode": "pa"}]
        self.assertEqual(next(p for p in pairs(both) if p.metric == "TTFT p50").ties, 1)      # neither answered: a tie
        for r in runs:                                                 # what the report reads beyond what compare does
            r["summary"] |= {"ttft_slo_ms": 1000, "e2e_ms": {"p95": 1}, "tpot_ms": {"p50": 1}, "errors": 0,
                             "throughput": {"output_tokens_per_s": 1}, "client": {"kept_up": True}}
        self.assertNotIn("| TTFT p50 | rr vs pa |", markdown(runs))

    def test_runs_that_replayed_different_traffic_are_refused(self):
        other = run("pa", 1, 90)
        other["trace"]["fingerprint"] = "sha256:" + "1" * 64
        with self.assertRaises(ResultsError):
            pairs([run("rr", 1, 120), other])


class ReplayRateTests(unittest.TestCase):
    def test_results_from_different_rates_are_not_comparable(self):
        from inference_routing_bench.results import ResultsError, build, comparable
        two = build("a", "t", "sha256:" + "0" * 64, [], None, speedup=2.0)
        three = build("b", "t", "sha256:" + "0" * 64, [], None, speedup=3.0)
        old = build("c", "t", "sha256:" + "0" * 64, [], None)                 # a result from before the field existed
        self.assertEqual(two["replay"], {"speedup": 2.0})
        self.assertEqual(old["replay"], {})
        comparable([two, old])                                              # an unrecorded rate is not a known difference
        with self.assertRaisesRegex(ResultsError, "different rates: 2.0x, 3.0x"):
            comparable([two, three])


class ComparableTests(unittest.TestCase):
    def test_runs_scored_against_different_objectives_are_not_compared(self):
        a, b = run("rr", 1, 100), run("pa", 1, 90)
        a["summary"]["ttft_slo_ms"], b["summary"]["ttft_slo_ms"] = 1000, 500
        with self.assertRaisesRegex(ResultsError, "different TTFT objectives: 1000 ms, 500 ms"):
            pairs([a, b])
        b["summary"]["ttft_slo_ms"] = 1000
        pairs([a, b])

    def test_runs_of_different_router_releases_are_not_compared(self):
        a, b, c = run("rr", 1, 100), run("pa", 1, 90), run("pb", 1, 95)
        a["cluster"]["router"], b["cluster"]["router"] = "v1.0.0", "v1.1.0"
        with self.assertRaisesRegex(ResultsError, "different llm-d Router releases: v1.0.0, v1.1.0"):
            pairs([a, b])
        b["cluster"]["router"] = "v1.0.0"
        pairs([a, b, c])                                           # one that records no release still compares
