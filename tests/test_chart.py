import re
import unittest

from inference_routing_bench.chart import HITS_X, svg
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

    def test_every_label_ends_before_the_hits_column(self):
        # The longest whisker ended where the bars' room does and its label began 6 px on, 34 px before the hits bar,
        # which is drawn after it: "88 / 752" showed as "88 / 7", the p95 of the router with the worst tail hidden.
        runs = [run("rr", 1, 274), run("rr", 2, 300), run("pa", 1, 90), run("pa", 2, 95)]     # p95 is four times p50 here
        labels = re.findall(r'<text x="([\d.]+)" y="\d+" fill="#334155">([\d,]+ / [\d,]+)</text>', svg(runs, "t"))
        self.assertEqual([label for _, label in labels], ["287 / 1,148", "92 / 370"])
        for x, label in labels:
            with self.subTest(label=label):
                self.assertLess(float(x) + 7 * len(label), HITS_X - 6)       # 7 px a character is what a browser draws
        whisker = re.search(r'<line x1="[\d.]+" y1="80" x2="([\d.]+)"', svg(runs, "t"))
        self.assertGreater(float(whisker.group(1)), 430)                     # and the bars still use the room they have


if __name__ == "__main__":
    unittest.main()
