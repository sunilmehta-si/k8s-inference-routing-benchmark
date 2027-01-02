import unittest

from inference_routing_bench import metrics, promtext
from inference_routing_bench.client import Result


def result(id="r", kind="rag", ttft=0.1, e2e=0.5, chunks=11, status=200, lateness=0.0, scheduled=0.0, cached=None, prompt=None, error=None):
    return Result(id, kind, "t", 100, 50, scheduled, lateness, status, ttft, e2e, chunks, prompt, chunks, cached, error)


class SummaryTests(unittest.TestCase):
    def test_percentiles_goodput_and_errors(self):
        rs = [result(f"r{i}", ttft=0.1 * (i + 1), e2e=0.1 * (i + 1) + 0.4, scheduled=float(i)) for i in range(10)]
        rs.append(result("bad", status=503, ttft=None, e2e=0.01, chunks=0, error="busy", scheduled=10.0))
        s = metrics.summarize(rs, ttft_slo_s=0.5)
        self.assertEqual((s["requests"], s["ok"], s["errors"]), (11, 10, 1))
        self.assertEqual(s["error_rate"], round(1 / 11, 4))
        self.assertEqual((s["ttft_ms"]["p50"], s["ttft_ms"]["p95"], s["ttft_ms"]["p99"]), (500.0, 1000.0, 1000.0))
        self.assertEqual(s["goodput"], round(5 / 11, 4))                # the failure counts as missing the objective
        self.assertEqual(s["tpot_ms"]["p50"], 40.0)                     # 0.4 s for the 10 tokens after the first
        self.assertEqual(s["status_counts"], {"200": 10, "503": 1})
        self.assertTrue(s["client"]["kept_up"])
        self.assertNotIn("server_cached_prompt_share", s)

    def test_the_objective_is_recorded_as_it_was_applied(self):
        # Goodput was scored against 100.4 ms and the result said 100, so a run scored against 100 passed as comparable
        # though the same latencies give another goodput.
        rs = [result("a", ttft=0.1002), result("b", ttft=0.05)]
        loose, tight = metrics.summarize(rs, ttft_slo_s=100.4 / 1000), metrics.summarize(rs, ttft_slo_s=0.1)
        self.assertEqual((loose["goodput"], tight["goodput"]), (1.0, 0.5))
        self.assertEqual((loose["ttft_slo_ms"], tight["ttft_slo_ms"]), (100.4, 100))
        self.assertIsInstance(metrics.summarize(rs, ttft_slo_s=1000.0 / 1000)["ttft_slo_ms"], int)      # as committed results have it
        self.assertEqual(metrics.summarize(rs, ttft_slo_s=0.0004)["ttft_slo_ms"], 0.4)

    def test_a_client_that_fell_behind_is_flagged_and_cache_reports_are_summed(self):
        rs = [result(f"r{i}", lateness=1.0, cached=c, prompt=100) for i, c in enumerate((0, 80, 100))]
        s = metrics.summarize(rs)
        self.assertFalse(s["client"]["kept_up"])
        self.assertEqual(s["server_cached_prompt_share"], 0.6)
        self.assertEqual(set(metrics.by_kind(rs + [result("c", kind="chat")])), {"chat", "rag"})
        self.assertEqual(metrics.summarize([])["requests"], 0)

    def test_output_tokens_are_the_servers_count_not_the_number_of_chunks(self):
        # A chunk can carry several tokens (vLLM merges what a busy stream has not read yet), and the result said
        # "output_tokens_per_s" of the chunks though the server had returned the tokens: 10 a second here, not 40.
        rs = [result(f"r{i}", e2e=2.0, chunks=10) for i in range(2)]
        for r in rs:
            r.completion_tokens = 40
        self.assertEqual(metrics.summarize(rs)["throughput"]["output_tokens_per_s"], 40.0)
        rs[1].completion_tokens = None                                  # a server that reports no usage: the chunks stand in
        self.assertEqual(metrics.summarize(rs)["throughput"]["output_tokens_per_s"], 25.0)


    def test_time_per_output_token_divides_by_tokens_not_by_chunks(self):
        # 40 tokens that came in 10 chunks over 1.95 s after the first: 50 ms a token, and the report's "Time per output
        # token" said 217, the time per chunk.
        r = result(ttft=0.05, e2e=2.0, chunks=10)
        r.completion_tokens = 40
        self.assertEqual(metrics.summarize([r])["tpot_ms"]["p50"], 50.0)
        r.completion_tokens = None                                      # no usage from the server: the chunks stand in
        self.assertEqual(metrics.summarize([r])["tpot_ms"]["p50"], 216.7)
        one = result(chunks=1)                                          # all of it in one chunk: nothing to time
        one.completion_tokens = 40
        self.assertIsNone(metrics.summarize([one])["tpot_ms"]["p50"])


class PromTextTests(unittest.TestCase):
    TEXT = """# HELP vllm:prefix_cache_hits_total Prefix cache hits
# TYPE vllm:prefix_cache_hits_total counter
vllm:prefix_cache_hits_total{engine="0",model_name="m"} 300
vllm:prefix_cache_queries_total{engine="0",model_name="m"} 1000
vllm:request_success_total{finished_reason="length",model_name="m"} 7
vllm:request_success_total{finished_reason="stop",model_name="m"} 3
garbage line
vllm:kv_cache_usage_perc{model_name="m"} NaN
"""

    def test_parse_sums_labels_and_delta_survives_a_restart(self):
        p = promtext.parse(self.TEXT)
        self.assertEqual((p[promtext.HITS], p[promtext.QUERIES], p[promtext.SUCCESS]), (300, 1000, 10))
        self.assertNotIn("garbage", p)
        d = promtext.delta({promtext.HITS: 100, promtext.SUCCESS: 4}, p)
        self.assertEqual((d[promtext.HITS], d[promtext.SUCCESS]), (200, 6))
        d = promtext.delta({promtext.HITS: 100, promtext.SUCCESS: 20}, p)
        self.assertEqual((d[promtext.HITS], d[promtext.SUCCESS]), (300, 10))      # a counter went down: all count from zero

    def test_a_restarted_pod_counts_from_zero_in_every_counter(self):
        # Each counter was judged alone: the hits had gone down and counted from zero (500), the queries were already
        # past their old value and counted from it (100), and the pod's hit rate was 500%.
        before = {promtext.HITS: 600.0, promtext.QUERIES: 900.0, promtext.SUCCESS: 9.0}
        after = {promtext.HITS: 500.0, promtext.QUERIES: 1000.0, promtext.SUCCESS: 10.0}
        self.assertEqual(promtext.delta(before, after), after)
        self.assertEqual(promtext.cluster_view({"sim-a": promtext.delta(before, after)})["prefix_cache_hit_rate"], 0.5)
        # a labelled counter is absent until its first increment, so one that is gone says the same
        gone = {promtext.QUERIES: 1000.0, promtext.SUCCESS: 10.0}
        self.assertEqual(promtext.delta(before, gone), gone)
        # a gauge that went down is a pod at work, not a restart
        gauge = "vllm:num_requests_running"
        self.assertEqual(promtext.delta({**before, gauge: 8.0}, {**before, promtext.SUCCESS: 12.0, gauge: 0.0})[promtext.SUCCESS], 3.0)

    def test_cluster_view_hit_rate_and_balance(self):
        view = promtext.cluster_view({
            "sim-a": {promtext.HITS: 900, promtext.QUERIES: 1000, promtext.SUCCESS: 30},
            "sim-b": {promtext.HITS: 100, promtext.QUERIES: 1000, promtext.SUCCESS: 10},
        })
        self.assertEqual(view["prefix_cache_hit_rate"], 0.5)
        self.assertEqual(view["requests_served"], 40)
        self.assertEqual(view["per_pod"]["sim-a"]["prefix_cache_hit_rate"], 0.9)
        self.assertEqual(view["balance"], round(1 / (2 * 0.75), 3))
        self.assertIsNone(promtext.cluster_view({"x": {}})["prefix_cache_hit_rate"])


class LabelValueTests(unittest.TestCase):
    def test_a_label_value_holding_a_brace_or_an_escaped_quote_still_counts(self):
        text = ('vllm:request_success_total{finished_reason="stop",model_name="a}b"} 3\n'
                'vllm:request_success_total{finished_reason="length",model_name="say \\"}\\" twice"} 4\n'
                'vllm:request_success_total{finished_reason="abort",model_name="m"} 5\n')
        self.assertEqual(promtext.parse(text), {"vllm:request_success_total": 12.0})
