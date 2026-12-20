import unittest

from inference_routing_bench.chart import svg
from tests.test_compare import run


class ChartTests(unittest.TestCase):
    def failed(self, mode, repeat):
        r = run(mode, repeat, 100)
        r["summary"]["ttft_ms"] = {"p50": None, "p95": None, "p99": None}       # every request failed
        return r

    def test_a_router_that_answered_nothing_is_not_drawn_as_the_fastest(self):
        text = svg([run("rr", 1, 100), self.failed("down", 1)], "t")
        down = text.split(">down<", 1)[1].split("<text x=\"16\"", 1)[0]
        self.assertNotIn('fill="#2563eb"', down)               # no p50 bar
        self.assertNotIn('fill="#93c5fd"', down)               # no p95 bar
        self.assertIn("no request answered", down)
        self.assertNotIn("0 / 0", text)

    def test_a_failed_repeat_does_not_pull_the_median_or_the_whisker_to_zero(self):
        text = svg([run("rr", 1, 100), run("rr", 2, 110), self.failed("rr", 3)], "t")
        self.assertIn("105 / 420", text)                         # medians of the two answered runs
        self.assertNotIn('x1="150.0"', text)                     # no whisker from the axis, where 0 ms is drawn


if __name__ == "__main__":
    unittest.main()
