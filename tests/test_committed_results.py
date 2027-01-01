import statistics
import unittest
from pathlib import Path

from inference_routing_bench.chart import svg
from inference_routing_bench.compare import held, pairs
from inference_routing_bench.report import markdown
from inference_routing_bench.results import by_mode, comparable, load

from .test_reproducible import FINGERPRINTS

ROOT = Path(__file__).resolve().parents[1]
MODES = ("round-robin", "load-aware", "prefix-aware", "prefix-load-aware")
CHART_TITLE = "chat-rag-mix on kind: 4 simulated vLLM pods, 1,672 requests, same trace for every router"


class CommittedResultsTests(unittest.TestCase):
    """The committed results are real cluster runs; these keep the report, chart and README honest about them."""

    def setUp(self):
        self.runs = [load(p) for m in MODES for p in sorted((ROOT / "results/chat-rag-mix").glob(f"{m}-r*.json"))]

    def test_every_router_has_the_same_repeats_each_from_a_recorded_ci_run(self):
        groups = dict(by_mode(self.runs))
        self.assertEqual(tuple(groups), MODES)
        repeats = {m: [r["repeat"] for r in rs] for m, rs in groups.items()}
        self.assertEqual(len({tuple(v) for v in repeats.values()}), 1, repeats)
        for r in self.runs:
            with self.subTest(mode=r["mode"], repeat=r["repeat"]):
                self.assertRegex(r["run_url"], r"^https://github\.com/sunilmehta-si/k8s-inference-routing-benchmark/actions/runs/\d+$")
                path = ROOT / "results/chat-rag-mix" / f"{r['mode']}-r{r['repeat']}.json"
                self.assertEqual(load(path), r)                                        # file name matches its contents

    def test_every_router_replayed_the_pinned_trace_against_the_same_servers(self):
        comparable(self.runs)
        self.assertEqual(len({r["tool_version"] for r in self.runs}), 1)
        self.assertEqual({r["trace"]["fingerprint"] for r in self.runs}, {FINGERPRINTS["chat-rag-mix"]})
        for r in self.runs:
            with self.subTest(mode=r["mode"]):
                self.assertEqual(r["summary"]["errors"], 0)
                self.assertTrue(r["summary"]["client"]["kept_up"])
                self.assertEqual(r["pods"]["requests_served"], r["trace"]["requests"])
                # the pods' counters and the cached tokens each response reported must add up: nothing uncounted
                self.assertAlmostEqual(r["pods"]["prefix_cache_hit_rate"], r["summary"]["server_cached_prompt_share"], delta=0.01)

    def test_report_and_chart_regenerate_exactly(self):
        self.assertEqual((ROOT / "results/chat-rag-mix/README.md").read_text(), markdown(self.runs))
        self.assertEqual((ROOT / "results/chat-rag-mix/chart.svg").read_text(), svg(self.runs, CHART_TITLE))

    def test_the_readme_quotes_the_committed_numbers(self):
        readme = (ROOT / "README.md").read_text()
        for mode, rs in by_mode(self.runs):
            with self.subTest(mode=mode):
                hit = statistics.median(r["pods"]["prefix_cache_hit_rate"] for r in rs)
                p50 = statistics.median(r["summary"]["ttft_ms"]["p50"] for r in rs)
                self.assertIn(f"{hit * 100:.1f}%", readme)
                self.assertIn(f"{p50:,.0f} ms", readme)

    def test_every_claim_the_readme_says_held_in_every_run_did(self):
        # (metric, winner, loser): each "What held in all eight runs" bullet in the README, as data.
        claims = [
            ("Prefix-cache hit rate", "prefix-aware", "round-robin"), ("Prefix-cache hit rate", "prefix-aware", "load-aware"),
            ("Prefix-cache hit rate", "prefix-load-aware", "round-robin"), ("Prefix-cache hit rate", "prefix-load-aware", "load-aware"),
            ("TTFT p50", "prefix-aware", "round-robin"), ("TTFT p50", "prefix-load-aware", "round-robin"),
            ("Load balance", "round-robin", "prefix-aware"), ("Load balance", "round-robin", "prefix-load-aware"),
            ("Load balance", "load-aware", "prefix-aware"), ("Load balance", "load-aware", "prefix-load-aware"),
            ("TTFT p99", "load-aware", "prefix-aware"), ("TTFT p99", "load-aware", "prefix-load-aware"),
            ("Goodput", "load-aware", "prefix-aware"), ("Goodput", "load-aware", "prefix-load-aware"),
            ("TTFT p95", "load-aware", "round-robin"),
            ("One-off TTFT p95", "load-aware", "prefix-aware"), ("One-off TTFT p95", "prefix-load-aware", "prefix-aware"),
        ]
        found = {(p.metric, p.winner, ({p.a, p.b} - {p.winner}).pop()) for p in held(self.runs)}
        for claim in claims:
            with self.subTest(claim=claim):
                self.assertIn(claim, found)
        # and the README's "did not hold" claims really didn't
        for metric in ("TTFT p99", "Goodput", "Load balance"):
            self.assertFalse({(metric, "prefix-load-aware", "prefix-aware"), (metric, "prefix-aware", "prefix-load-aware")} & found)
        self.assertNotIn(("One-off TTFT p95", "round-robin", "prefix-aware"), found)   # seven runs of eight, not all



class DatasetIndexTests(unittest.TestCase):
    def test_the_readme_lists_every_committed_dataset_with_its_router_count(self):
        readme = (ROOT / "README.md").read_text()
        for d in sorted(p for p in (ROOT / "results").iterdir() if p.is_dir()):
            routers = len({f.name.rsplit("-r", 1)[0] for f in d.glob("*-r*.json")})
            with self.subTest(dataset=d.name):
                self.assertIn(f"| [{d.name}](results/{d.name}/README.md) | ", readme)
                row = next(l for l in readme.splitlines() if l.startswith(f"| [{d.name}]("))
                urls = sorted({load(f)["run_url"] for f in d.glob("*-r*.json")})
                cells = [c.strip() for c in row.strip("|").split("|")]       # dataset, question, routers, runs
                self.assertEqual(cells[2], str(routers), row)
                for url in urls:                                          # every CI run the dataset came from is linked
                    self.assertIn(f"]({url})", cells[3], row)

    def test_the_readme_counts_and_describes_every_router_and_dataset(self):
        # The table under "seventeen ways" had twelve rows, none of them a precise-* router, and "What the sixteen
        # datasets say" summed up seventeen.
        readme = (ROOT / "README.md").read_text()
        numbers = {16: "sixteen", 17: "seventeen", 18: "eighteen", 19: "nineteen", 20: "twenty"}
        routers = sorted(p.stem for p in (ROOT / "deploy/router").glob("*.yaml") if p.stem != "common")
        table = readme.split("| Router | What it looks at |")[1].split("\n\n")[0]
        for router in ["round-robin", *routers]:
            self.assertIn(f"\n| `{router}` | ", table)
        self.assertIn(f"through {numbers[len(routers) + 1]} ways of spreading requests", readme)
        self.assertIn(f"The last {numbers[len(routers)]} are the [llm-d Router]", readme)
        datasets = sum(1 for p in (ROOT / "results").iterdir() if p.is_dir())
        self.assertIn(f"What the {numbers[datasets]} datasets say", readme)


class DocumentClaimTests(unittest.TestCase):
    """Sentences in the README and docs that sum up or compare datasets, each checked against the committed runs."""

    def runs(self, dataset, mode):
        return [load(p) for p in sorted((ROOT / "results" / dataset).glob("*.json")) if load(p)["mode"] == mode]

    def median(self, dataset, mode, metric):
        get = {"goodput": lambda r: r["summary"]["goodput"], "balance": lambda r: r["pods"]["balance"]}.get(
            metric, lambda r: r["summary"]["ttft_ms"][metric])
        return statistics.median(get(r) for r in self.runs(dataset, mode))

    def text(self, path="README.md"):
        return " ".join((ROOT / path).read_text().split())

    def test_the_short_answer_names_the_best_router_on_eight_pods(self):
        # It said prefix-active "still has the best median and tail"; prefix-active-p2 beat its p95 and p99 in every run.
        self.assertLess(self.median("eight-pods", "prefix-active-p2", "p99"), self.median("eight-pods", "prefix-active", "p99"))
        short = self.text().split("**The short answer so far.**")[1].split("## The traces")[0]
        self.assertNotIn("best median and tail", short)
        self.assertIn("still beats round-robin and load-aware on median, p99 and hits; at prefix weight 2 the tail is better again", short)

    def test_what_saturation_costs_the_service(self):
        # "47% of its requests miss the objective": 47% is the goodput, the share that met it.
        goodput = self.median("speedup-4", "round-robin", "goodput")
        self.assertIn(f"and {1 - goodput:.0%} of its requests miss the objective", self.text())
        self.assertIn(f"passes a second, goodput {goodput:.0%}", self.text())

    def test_how_far_round_robin_trails_at_twice_the_rate(self):
        # "1.8x" is what eight pods gave (116 against 67 ms). On the four pods of the sentence, no pair of medians in
        # any dataset at twice the rate reaches it.
        def medians(mode):
            return [self.median(d.name, mode, "p50") for d in sorted((ROOT / "results").iterdir())
                    if (first := next(iter(self.runs(d.name, mode)), None)) and first["trace"]["name"] == "chat-rag-mix"
                    and first["cluster"]["model_server"]["replicas"] == 4 and not d.name.startswith("speedup-")]
        service, router = medians("round-robin"), medians("prefix-active")
        self.assertLess(max(service) / min(router), 1.75)
        self.assertEqual(f"{statistics.median(service) / statistics.median(router):.1f}", "1.6")
        text = self.text()
        self.assertNotIn("1.8x", text)
        self.assertIn(f"about 1.6x `prefix-active`'s ({min(service):.0f} to {max(service):.0f} against {min(router):.0f} to "
                      f"{max(router):.0f} ms, from different CI runs)", text)

    def test_how_much_of_the_gain_survives_without_a_cache(self):
        # "keep their whole latency advantage" on the control: the median's fell from about a third to 6 or 7%.
        def off(dataset, router, metric):
            return 1 - self.median(dataset, router, metric) / self.median(dataset, "round-robin", metric)
        routers = ("router-default", "prefix-active", "prefix-active-p2")
        median, p99 = [off("one-off-heavy", r, "p50") for r in routers], [off("one-off-heavy", r, "p99") for r in routers]
        self.assertEqual((round(min(median) * 100), round(max(median) * 100)), (6, 7))
        self.assertEqual((round(min(p99) * 100), round(max(p99) * 100)), (22, 32))
        for r in ("router-default", "prefix-active-p2"):                      # beside round-robin in the same run
            self.assertAlmostEqual(off("head-to-head", r, "p50"), 1 / 3, delta=0.02)
        for path in ("README.md", "docs/methodology.md"):
            text = self.text(path)
            self.assertNotIn("whole latency advantage", text)
            self.assertRegex(text, r"6 to 7% off round-robin's( median)?, against about a third")
            self.assertIn("22 to 32% off its p99", text)
        self.assertNotIn("about 25% off the p99", self.text())

    def test_how_often_the_cluster_workflow_runs_each_router(self):
        # "reruns every router three times each week and on every code change": the week runs six of them, a push one repeat.
        import json
        import re

        import yaml
        flow = yaml.safe_load((ROOT / ".github/workflows/cluster.yml").read_text())
        matrix = flow["jobs"]["run"]["strategy"]["matrix"]
        self.assertIn("github.event_name == 'push' && '[1]' || '[1, 2, 3]'", matrix["repeat"])
        weekly = json.loads(re.search(r"'schedule' && '(\[[^\]]*\])'", matrix["mode"]).group(1))
        self.assertEqual(len(weekly), 6)
        text = self.text()
        self.assertNotIn("reruns every router three times each week", text)
        self.assertIn("reruns six of the routers three times each week, and every router once on a code change", text)
        self.assertNotIn("Four routers on kind", text)
        self.assertNotIn("three per CI run", text)

    def test_what_the_methodology_says_of_the_servers_and_the_limits(self):
        # "500m in every committed dataset" (render-cpu is the one at 1000m), "one trace, one cluster size" (two of
        # each), and a simulator release the deployment no longer runs.
        cpu, pods, traces, images = {}, set(), set(), set()
        for d in sorted(p for p in (ROOT / "results").iterdir() if p.is_dir()):
            for r in (load(p) for p in d.glob("*.json")):
                server = r["cluster"]["model_server"]
                cpu.setdefault(server.get("render_cpu", "500m"), set()).add(d.name)
                pods.add(server["replicas"])
                traces.add(r["trace"]["name"])
                images.add(server["image"].rsplit(":", 1)[1])
        self.assertEqual((cpu["1000m"], set(cpu)), ({"render-cpu"}, {"500m", "1000m"}))
        self.assertEqual((len(traces), len(pods), images), (2, 2, {"v1.0.0"}))
        text = self.text("docs/methodology.md")
        self.assertIn("It is 500m in every committed dataset but `render-cpu`, which asks for 1000m", text)
        self.assertIn("**Two traces, two pool sizes.**", text)
        self.assertIn("The committed datasets all ran simulator v1.0.0", text)

    def test_what_the_methodology_says_of_datasets_from_more_than_one_ci_run(self):
        # It named the precise dataset alone and put its two dispatches "a few hours apart"; the last result of the first
        # is five minutes older than the first of the second. chat-rag-mix came from four runs, as the README's table says.
        from datetime import datetime
        several = {}
        for d in sorted(p for p in (ROOT / "results").iterdir() if p.is_dir()):
            finished = {}
            for r in (load(p) for p in d.glob("*.json")):
                finished.setdefault(r["run_url"], []).append((datetime.fromisoformat(r["finished_at"].replace("Z", "+00:00")), r["repeat"]))
            if len(finished) > 1:
                several[d.name] = sorted(finished.values())
        self.assertEqual({name: [sorted({n for _, n in run}) for run in runs] for name, runs in several.items()},
                         {"chat-rag-mix": [[1], [2], [3, 4, 5], [6, 7, 8]], "precise": [[1, 2, 3], [4, 5, 6, 7, 8]]})
        first, second = several["precise"]
        self.assertEqual(round((min(second)[0] - max(first)[0]).total_seconds() / 60), 5)
        text = self.text("docs/methodology.md")
        self.assertNotIn("a few hours apart", text)
        self.assertIn("The chat-rag-mix dataset came from four runs within an hour (repeats 1, 2, 3 to 5 and 6 to 8)", text)
        self.assertIn("the precise dataset from two dispatches of the same commit minutes apart (repeats 1 to 3, then 4 to 8)", text)

    def test_the_weight_two_pile_up_on_eight_pods_in_each_dataset(self):
        # "balance 0.52, as in the eight-pod dataset": that one has 0.60, as the README says.
        self.assertAlmostEqual(self.median("precise-eight-pods", "prefix-active-p2", "balance"), 0.52, delta=0.0051)
        self.assertAlmostEqual(self.median("eight-pods", "prefix-active-p2", "balance"), 0.60, delta=0.0051)     # 0.595
        self.assertIn("(balance 0.52, against 0.60 in the eight-pod dataset)", self.text("docs/scorers.md"))
        self.assertIn("its pile-up comes back (balance 0.52 and 0.60 in two datasets)", self.text())


class _OneRunDataset:
    """A dataset from one CI run: eight clean repeats of each router, a report and chart that regenerate exactly."""
    DIR = MODES_HERE = TITLE = REPORT_TITLE = None

    def setUp(self):
        self.dir = ROOT / "results" / self.DIR
        self.runs = [load(p) for m in self.MODES_HERE for p in sorted(self.dir.glob(f"{m}-r*.json"))]
        self.found = {(p.metric, p.winner, ({p.a, p.b} - {p.winner}).pop()) for p in held(self.runs)}

    TRACE = "chat-rag-mix"

    CI_RUNS = 1      # dispatches the repeats came from; more than one when a run's repeats were split over dispatches

    def test_one_clean_ci_run_with_eight_repeats_of_every_router(self):
        comparable(self.runs)
        self.assertEqual(len({r["tool_version"] for r in self.runs}), 1)
        self.assertEqual({r["trace"]["fingerprint"] for r in self.runs}, {FINGERPRINTS[self.TRACE]})
        self.assertEqual(len({r["run_url"] for r in self.runs}), self.CI_RUNS)
        groups = dict(by_mode(self.runs))
        self.assertEqual(tuple(groups), self.MODES_HERE)
        for mode, rs in groups.items():
            with self.subTest(mode=mode):
                self.assertEqual([r["repeat"] for r in rs], list(range(1, 9)))
                for r in rs:
                    self.assertEqual(r["summary"]["errors"], 0)
                    self.assertTrue(r["summary"]["client"]["kept_up"])
                    self.assertEqual(r["pods"]["requests_served"], r["trace"]["requests"])

    PODS = 4
    RENDER_CPU = "500m"      # the render server's CPU request; results from before the input record none, which meant 500m

    def test_the_servers_are_the_ones_the_dataset_says(self):
        self.assertEqual({r["cluster"]["model_server"].get("render_cpu", "500m") for r in self.runs}, {self.RENDER_CPU})

    def test_report_and_chart_regenerate_exactly(self):
        self.assertEqual((self.dir / "README.md").read_text(), markdown(self.runs, self.REPORT_TITLE))
        self.assertIn(f" on {self.PODS} simulated vLLM pods,", (self.dir / "README.md").read_text().splitlines()[0])
        self.assertEqual({r["cluster"]["model_server"]["replicas"] for r in self.runs}, {self.PODS})
        self.assertEqual((self.dir / "chart.svg").read_text(), svg(self.runs, self.TITLE))


class LoadWeightResultsTests(_OneRunDataset, unittest.TestCase):
    """Does weighting load twice the prefix spread the work?"""
    DIR, REPORT_TITLE = "load-weight", "load-weight (chat-rag-mix)"
    MODES_HERE = MODES + ("prefix-load-2x",)
    TITLE = "Load weighted 2x next to the prefix scorer: 4 simulated vLLM pods, 1,672 requests"

    def test_what_the_readme_says_about_doubling_the_load_weight(self):
        for baseline in ("round-robin", "load-aware"):
            with self.subTest(baseline=baseline):
                # it keeps what prefix scoring buys...
                self.assertIn(("Prefix-cache hit rate", "prefix-load-2x", baseline), self.found)
                self.assertIn(("TTFT p50", "prefix-load-2x", baseline), self.found)
                # ...and still piles work onto a few pods, with the tail that comes with it
                for metric in ("Load balance", "TTFT p99", "Goodput"):
                    self.assertIn((metric, baseline, "prefix-load-2x"), self.found)
        # "like the other two prefix routers", the README said of both; only their hit rates did, not their medians
        for router, wins in (("prefix-aware", 5), ("prefix-load-aware", 8)):
            for baseline in ("round-robin", "load-aware"):
                self.assertIn(("Prefix-cache hit rate", router, baseline), self.found)
            self.assertNotIn(("TTFT p50", router, "load-aware"), self.found)
            pair = next(p for p in pairs(self.runs) if p.metric == "TTFT p50" and {p.a, p.b} == {router, "round-robin"})
            self.assertEqual(pair.a_better if pair.a == router else pair.b_better, wins)
        readme = " ".join((ROOT / "README.md").read_text().split())
        self.assertNotIn("in every run, like the other two prefix routers", readme)
        self.assertIn("The other two prefix routers' hit rates did too, but not their medians: both lost to load-aware's in two "
                      "runs of eight, and prefix-only's to round-robin's in three.", readme)
        # and against equal weights it changed nothing that held in every run
        self.assertEqual({f for f in self.found if {f[1], f[2]} == {"prefix-load-aware", "prefix-load-2x"}}, set())


class QueueThresholdResultsTests(_OneRunDataset, unittest.TestCase):
    """Does a queue threshold at the pods' concurrency let load count?"""
    DIR, REPORT_TITLE = "queue-threshold", "queue-threshold (chat-rag-mix)"
    MODES_HERE = ("load-aware", "prefix-load-aware", "prefix-load-q8")
    TITLE = "Load scorer queue threshold 8 instead of 128: 4 simulated vLLM pods, 1,672 requests"

    def test_what_the_readme_says_about_the_queue_threshold(self):
        # load-aware still spreads the work and has the tail; the threshold did not move prefix-load-q8 off the pile-up
        for metric in ("Load balance", "TTFT p99", "Goodput"):
            self.assertIn((metric, "load-aware", "prefix-load-q8"), self.found)
        self.assertIn(("Prefix-cache hit rate", "prefix-load-q8", "load-aware"), self.found)
        self.assertEqual({f for f in self.found if {f[1], f[2]} == {"prefix-load-aware", "prefix-load-q8"}}, set())


class ScorerResultsTests(_OneRunDataset, unittest.TestCase):
    """Do the router's other load scorers, which rescale across the pods, spread the work?"""
    DIR, REPORT_TITLE = "scorers", "scorers (chat-rag-mix)"
    MODES_HERE = ("load-aware", "prefix-load-aware", "router-default", "prefix-queue", "prefix-running", "prefix-active")
    TITLE = "The router's load scorers next to the prefix scorer: 4 simulated vLLM pods, 1,672 requests"

    def test_what_the_readme_says_about_the_other_load_scorers(self):
        others = set(self.MODES_HERE)
        # prefix-active: better than prefix-load-aware on latency, goodput and balance, and than load-aware on latency,
        # goodput and hits, at the same balance; prefix-load-aware keeps more hits
        for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Goodput", "Load balance"):
            self.assertIn((metric, "prefix-active", "prefix-load-aware"), self.found)
        for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Goodput", "Prefix-cache hit rate"):
            self.assertIn((metric, "prefix-active", "load-aware"), self.found)
        self.assertIn(("Prefix-cache hit rate", "prefix-load-aware", "prefix-active"), self.found)
        self.assertNotIn("Load balance", {f[0] for f in self.found if {f[1], f[2]} == {"load-aware", "prefix-active"}})
        # prefix-running: most even of the prefix routers, fewest hits of them; prefix-active beats it on tail and hits
        for other in others - {"load-aware", "prefix-running"}:
            self.assertIn(("Load balance", "prefix-running", other), self.found)
            self.assertIn(("Prefix-cache hit rate", other, "prefix-running"), self.found)
        for metric in ("TTFT p95", "TTFT p99", "Prefix-cache hit rate"):
            self.assertIn((metric, "prefix-active", "prefix-running"), self.found)
        # prefix-queue: balance near prefix-load-aware's and below load-aware's; lower median than prefix-load-aware
        self.assertIn(("Load balance", "load-aware", "prefix-queue"), self.found)
        self.assertIn(("TTFT p50", "prefix-queue", "prefix-load-aware"), self.found)
        # router-default: more hits than every router but prefix-queue in every run (against prefix-queue only by
        # median), better latencies than prefix-load-aware, still less even than load-aware
        for other in others - {"router-default", "prefix-queue"}:
            self.assertIn(("Prefix-cache hit rate", "router-default", other), self.found)
        self.assertNotIn("Prefix-cache hit rate", {f[0] for f in self.found if {f[1], f[2]} == {"router-default", "prefix-queue"}})
        for metric in ("TTFT p50", "TTFT p95", "TTFT p99"):
            self.assertIn((metric, "router-default", "prefix-load-aware"), self.found)
        self.assertIn(("Load balance", "load-aware", "router-default"), self.found)


class ActiveWeightResultsTests(_OneRunDataset, unittest.TestCase):
    """What does weighting the prefix, then the in-flight count, twice buy prefix-active?"""
    DIR, REPORT_TITLE = "active-weights", "active-weights (chat-rag-mix)"
    MODES_HERE = ("prefix-active", "prefix-active-p2", "prefix-active-a2")
    TITLE = "prefix-active with the prefix, then the in-flight count, weighted twice: 4 simulated vLLM pods, 1,672 requests"

    def test_what_the_readme_says_about_the_weights(self):
        for metric in ("TTFT p95", "Prefix-cache hit rate", "Chat TTFT p95", "RAG TTFT p95"):
            self.assertIn((metric, "prefix-active-p2", "prefix-active"), self.found)
        wins = {p.metric: {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs)
                if {p.a, p.b} == {"prefix-active", "prefix-active-p2"}}
        self.assertEqual(wins["TTFT p99"]["prefix-active-p2"], 7)             # "seven of eight"
        self.assertEqual(wins["One-off TTFT p95"]["prefix-active-p2"], 6)     # "six of eight"
        self.assertEqual((wins["TTFT p50"]["prefix-active"], wins["Goodput"]["prefix-active"]), (7, 6))
        self.assertIn(("Load balance", "prefix-active", "prefix-active-p2"), self.found)
        for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Prefix-cache hit rate"):
            self.assertIn((metric, "prefix-active", "prefix-active-a2"), self.found)
        self.assertIn(("Load balance", "prefix-active-a2", "prefix-active-p2"), self.found)
        self.assertNotIn("TTFT p50", {f[0] for f in self.found if {f[1], f[2]} == {"prefix-active", "prefix-active-p2"}})


class HeadToHeadResultsTests(_OneRunDataset, unittest.TestCase):
    """The two routers with the most cache hits in the same run, beside prefix-only and round-robin."""
    DIR, REPORT_TITLE = "head-to-head", "head-to-head (chat-rag-mix)"
    MODES_HERE = ("round-robin", "prefix-aware", "router-default", "prefix-active-p2")
    TITLE = "The two routers with the most cache hits, next to prefix-only and round-robin: 4 simulated vLLM pods, 1,672 requests"

    def test_what_the_readme_says_about_the_head_to_head(self):
        wins = {p.metric: {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs)
                if {p.a, p.b} == {"router-default", "prefix-active-p2"}}
        self.assertEqual({f[0] for f in self.found if {f[1], f[2]} == {"router-default", "prefix-active-p2"}}, set())
        self.assertEqual((wins["TTFT p50"]["prefix-active-p2"], wins["Prefix-cache hit rate"]["prefix-active-p2"],
                          wins["TTFT p99"]["prefix-active-p2"], wins["Load balance"]["prefix-active-p2"]), (5, 5, 7, 7))
        for best in ("router-default", "prefix-active-p2"):
            for other in ("prefix-aware", "round-robin"):
                self.assertIn(("TTFT p50", best, other), self.found)
                self.assertIn(("Prefix-cache hit rate", best, other), self.found)
        self.assertIn(("Load balance", "prefix-active-p2", "prefix-aware"), self.found)
        p99 = sorted(r["summary"]["ttft_ms"]["p99"] for r in self.runs if r["mode"] == "prefix-active-p2")
        self.assertGreater(p99[-1], 3000)
        readme = " ".join((ROOT / "README.md").read_text().split())       # it gave the other seven 650 to 720 ms
        self.assertIn(f"had a p99 of {p99[-1] / 1000:.1f} s** against {p99[0]:.0f} to {p99[-2]:.0f} ms in the other seven", readme)


class EightPodResultsTests(_OneRunDataset, unittest.TestCase):
    """The same trace on eight pods instead of four: does the pile-up grow with the pool, and does spreading still pay?"""
    DIR, REPORT_TITLE, PODS = "eight-pods", "eight-pods (chat-rag-mix)", 8
    MODES_HERE = ("round-robin", "load-aware", "prefix-aware", "router-default", "prefix-active", "prefix-active-p2")
    TITLE = "Eight simulated vLLM pods instead of four: chat-rag-mix, 1,672 requests"

    def test_what_the_readme_says_about_eight_pods(self):
        prefix_routers = ("prefix-aware", "router-default", "prefix-active-p2")
        for even in ("round-robin", "load-aware"):
            for piled in prefix_routers:
                self.assertIn(("Load balance", even, piled), self.found)
            for metric in ("TTFT p50", "TTFT p99", "Prefix-cache hit rate"):
                self.assertIn((metric, "prefix-active", even), self.found)
            self.assertNotIn("Load balance", {f[0] for f in self.found if {f[1], f[2]} == {"prefix-active", even}})
        for piled in prefix_routers:
            self.assertIn(("Load balance", "prefix-active", piled), self.found)
        for metric in ("TTFT p99", "Prefix-cache hit rate"):
            self.assertIn((metric, "prefix-active-p2", "prefix-active"), self.found)
        wins = {p.metric: {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs) if {p.a, p.b} == {"prefix-active", "prefix-active-p2"}}
        self.assertEqual(wins["TTFT p50"]["prefix-active-p2"], 5)
        self.assertEqual({f[0] for f in self.found if {f[1], f[2]} == {"round-robin", "load-aware"}}, set())
        for metric in ("TTFT p99", "Goodput"):
            self.assertIn((metric, "round-robin", "prefix-aware"), self.found)
        medians = {m: sorted(r["pods"]["balance"] for r in self.runs if r["mode"] == m)[3:5] for m in prefix_routers}
        for m, (lo, hi) in medians.items():
            self.assertLess((lo + hi) / 2, 0.61, m)                                # the pile-up numbers in the table


class PreciseResultsTests(_OneRunDataset, unittest.TestCase):
    """The picker's estimate of each pod's cache against the pods' real contents, read from their KV-cache events:
    three approximate routers and their precise counterparts, same scorers and weights."""
    DIR, REPORT_TITLE = "precise", "precise (chat-rag-mix)"
    MODES_HERE = ("prefix-aware", "precise-aware", "prefix-active", "precise-active", "prefix-queue", "precise-queue")
    TITLE = "Real cache contents instead of the picker's estimate: 4 simulated vLLM pods, 1,672 requests"
    CI_RUNS = 2      # repeats 1-3 and 4-8 were two dispatches of the same commit, minutes apart

    def test_what_the_readme_says_about_the_precise_index(self):
        pairs_here = (("precise-aware", "prefix-aware"), ("precise-active", "prefix-active"), ("precise-queue", "prefix-queue"))
        for precise, approximate in pairs_here:
            self.assertIn(("Prefix-cache hit rate", precise, approximate), self.found)        # every pair, every run
        for precise, approximate in pairs_here[1:]:
            for metric in ("TTFT p99", "Goodput", "RAG TTFT p95"):
                self.assertIn((metric, precise, approximate), self.found)
        # the cost: a tokenizer round trip per request; prefix-active keeps the better median in every run
        self.assertIn(("TTFT p50", "prefix-active", "precise-active"), self.found)
        wins = {(p.metric, frozenset((p.a, p.b))): {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs)}
        self.assertEqual(wins[("TTFT p99", frozenset(pairs_here[0]))]["precise-aware"], 7)
        self.assertEqual(wins[("TTFT p50", frozenset(pairs_here[2]))]["precise-queue"], 1)
        # no pair settles the load balance; the precise index changes where prompts go, not how the load scorer pulls
        self.assertEqual({f[0] for f in self.found if {f[1], f[2]} in [set(p) for p in pairs_here]} & {"Load balance"}, set())
        hits = {m: sorted(r["pods"]["prefix_cache_hit_rate"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        for precise, approximate in pairs_here:
            gain = sum(hits[precise]) / 2 - sum(hits[approximate]) / 2
            self.assertTrue(0.02 <= gain <= 0.035, (precise, gain))                     # "two to three points" in the README


class PreciseSpecResultsTests(_OneRunDataset, unittest.TestCase):
    """Speculative indexing on the precise index: does crediting the chosen pod at once, before its event arrives,
    win back any of the median the estimate still holds?"""
    DIR, REPORT_TITLE = "precise-spec", "precise-spec (chat-rag-mix)"
    MODES_HERE = ("prefix-active", "precise-active", "precise-active-spec")
    TITLE = "Speculative indexing on the precise index: 4 simulated vLLM pods, 1,672 requests"

    def test_what_the_readme_says_about_speculative_indexing(self):
        for precise in ("precise-active", "precise-active-spec"):
            for metric in ("TTFT p99", "Goodput", "Prefix-cache hit rate", "RAG TTFT p95"):
                self.assertIn((metric, precise, "prefix-active"), self.found)            # the precise result again
            self.assertIn(("TTFT p50", "prefix-active", precise), self.found)             # and its median cost again
        self.assertIn(("TTFT p95", "precise-active-spec", "prefix-active"), self.found)
        # speculative indexing: a small gain that did not hold in every run; the README says seven of eight
        pair = frozenset(("precise-active", "precise-active-spec"))
        wins = {p.metric: {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs) if frozenset((p.a, p.b)) == pair}
        for metric in ("TTFT p50", "TTFT p95", "Prefix-cache hit rate", "RAG TTFT p95"):
            self.assertEqual(wins[metric]["precise-active-spec"], 7, metric)
        self.assertEqual(wins["TTFT p99"]["precise-active-spec"], 4)
        self.assertEqual({f[0] for f in self.found if {f[1], f[2]} == set(pair)}, set())
        p50 = {m: sorted(r["summary"]["ttft_ms"]["p50"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        medians = {m: sum(v) / 2 for m, v in p50.items()}
        self.assertLess(medians["precise-active-spec"], medians["precise-active"])
        self.assertLess(medians["prefix-active"] + 4, medians["precise-active-spec"])      # the round trip still shows


class PreciseP2ResultsTests(_OneRunDataset, unittest.TestCase):
    """The best approximate router, prefix at weight 2, with the real cache picture: does the gain survive when the
    prefix score already dominates?"""
    DIR, REPORT_TITLE = "precise-p2", "precise-p2 (chat-rag-mix)"
    MODES_HERE = ("prefix-active-p2", "precise-active-p2")
    TITLE = "The best approximate router with the real cache picture: 4 simulated vLLM pods, 1,672 requests"

    def test_what_the_readme_says_about_the_precise_index_at_prefix_weight_two(self):
        for metric in ("TTFT p99", "Goodput"):
            self.assertIn((metric, "precise-active-p2", "prefix-active-p2"), self.found)
        self.assertIn(("TTFT p50", "prefix-active-p2", "precise-active-p2"), self.found)
        # the hits gain is gone: at weight 2 both pickers already keep a document on one pod
        wins = {p.metric: {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs)}
        self.assertEqual(wins["Prefix-cache hit rate"]["prefix-active-p2"], 7)
        self.assertEqual({f[0] for f in self.found} & {"Prefix-cache hit rate", "TTFT p95", "Load balance"}, set())
        hits = {m: sorted(r["pods"]["prefix_cache_hit_rate"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        self.assertLess(abs(sum(hits["precise-active-p2"]) - sum(hits["prefix-active-p2"])) / 2, 0.01)       # within a point


class PreciseEightPodResultsTests(_OneRunDataset, unittest.TestCase):
    """The real cache picture on eight pods: does its gain grow with the pool like the pile-up did, and does
    speculative indexing still help when a burst has eight pods to land on?"""
    DIR, REPORT_TITLE, PODS = "precise-eight-pods", "precise-eight-pods (chat-rag-mix)", 8
    MODES_HERE = ("round-robin", "prefix-active", "precise-active", "precise-active-spec", "prefix-active-p2", "precise-active-p2")
    TITLE = "The real cache picture on eight pods: chat-rag-mix, 1,672 requests"

    def test_what_the_readme_says_about_eight_pods_with_the_precise_index(self):
        wins = {(p.metric, frozenset((p.a, p.b))): {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs)}
        # weight 1: the precise index wins the tail and the hits in every run, the approximate router the median in seven
        for metric in ("TTFT p95", "TTFT p99", "Goodput", "Prefix-cache hit rate"):
            self.assertIn((metric, "precise-active", "prefix-active"), self.found)
        self.assertEqual(wins[("TTFT p50", frozenset(("precise-active", "prefix-active")))]["prefix-active"], 7)
        # weight 2: the approximate router keeps more hits and the better median and p95 in every run, the precise one
        # spreads the pile-up (balance 0.68 against 0.52) and holds goodput; p99 went its way in six
        for metric in ("Prefix-cache hit rate", "TTFT p50", "TTFT p95", "RAG TTFT p95"):
            self.assertIn((metric, "prefix-active-p2", "precise-active-p2"), self.found)
        for metric in ("Load balance", "Goodput"):
            self.assertIn((metric, "precise-active-p2", "prefix-active-p2"), self.found)
        self.assertEqual(wins[("TTFT p99", frozenset(("precise-active-p2", "prefix-active-p2")))]["precise-active-p2"], 6)
        # speculative indexing turns against itself on eight pods: fewer hits and a worse spread in every run
        for metric in ("Prefix-cache hit rate", "Load balance"):
            self.assertIn((metric, "precise-active", "precise-active-spec"), self.found)
        self.assertEqual(wins[("TTFT p95", frozenset(("precise-active", "precise-active-spec")))]["precise-active"], 7)
        balance = {m: sorted(r["pods"]["balance"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        self.assertLess(sum(balance["prefix-active-p2"]) / 2, 0.55)
        self.assertGreater(sum(balance["precise-active-p2"]) / 2, 0.65)
        self.assertGreater(sum(balance["precise-active"]) / 2, sum(balance["precise-active-spec"]) / 2 + 0.05)


class PreciseControlResultsTests(_OneRunDataset, unittest.TestCase):
    """The precise router on the control trace: with nothing to cache, what does the tokenizer round trip cost, and
    does anything else differ from the approximate router?"""
    DIR, REPORT_TITLE, TRACE = "precise-control", "precise-control (one-off-heavy)", "one-off-heavy"
    MODES_HERE = ("round-robin", "prefix-active", "precise-active")
    TITLE = "The real cache picture when nothing repeats: one-off-heavy, 1,472 requests"

    def test_what_the_readme_says_about_the_precise_router_on_the_control(self):
        wins = {(p.metric, frozenset((p.a, p.b))): {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs)}
        pair = frozenset(("precise-active", "prefix-active"))
        # the medians are level: the round trip hides behind a long prompt's prefill
        self.assertEqual(wins[("TTFT p50", pair)]["precise-active"], 4)
        p50 = {m: sorted(r["summary"]["ttft_ms"]["p50"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        self.assertLess(abs(sum(p50["precise-active"]) - sum(p50["prefix-active"])) / 2, 5)
        # and the tail still went to the precise router in every run, with nothing to find in the cache
        for metric in ("TTFT p99", "Goodput"):
            self.assertIn((metric, "precise-active", "prefix-active"), self.found)
        for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Goodput"):
            self.assertIn((metric, "precise-active", "round-robin"), self.found)
        hits = {m: sorted(r["pods"]["prefix_cache_hit_rate"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        for m, (lo, hi) in hits.items():
            self.assertLess((lo + hi) / 2, 0.05, m)                                 # 3 to 4% everywhere


class RenderCpuResultsTests(_OneRunDataset, unittest.TestCase):
    """Is the precise router's median cost the tokenizer's CPU or the hop? The render server at 1000m instead of 500m."""
    DIR, REPORT_TITLE, RENDER_CPU = "render-cpu", "render-cpu (chat-rag-mix)", "1000m"
    MODES_HERE = ("prefix-active", "precise-active")
    TITLE = "The render server at 1000m CPU: chat-rag-mix, 1,672 requests"

    def test_what_the_readme_says_about_doubling_the_render_cpu(self):
        # the same picture as at 500m: median to the estimate, tail and hits to the index, in every run
        self.assertIn(("TTFT p50", "prefix-active", "precise-active"), self.found)
        for metric in ("TTFT p95", "TTFT p99", "Goodput", "Prefix-cache hit rate", "RAG TTFT p95"):
            self.assertIn((metric, "precise-active", "prefix-active"), self.found)
        p50 = {m: sorted(r["summary"]["ttft_ms"]["p50"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        gap = (sum(p50["precise-active"]) - sum(p50["prefix-active"])) / 2
        self.assertTrue(9 <= gap <= 14, gap)                                         # 11 ms here, 13 ms at 500m: the hop, not the CPU


class SpeedupThreeResultsTests(_OneRunDataset, unittest.TestCase):
    """The same trace replayed at three times its rate instead of two: what happens to the gaps when the pods are busy."""
    DIR, REPORT_TITLE = "speedup-3", "speedup-3 (chat-rag-mix)"
    MODES_HERE = ("round-robin", "prefix-active", "precise-active", "prefix-active-p2", "precise-active-p2")
    TITLE = "Three times the trace's rate: 4 simulated vLLM pods, 1,672 requests"

    def test_the_client_sent_half_as_fast_again_as_every_other_dataset(self):
        # results from before 0.6.0 do not record the speedup; the request rate the client achieved does
        rate = lambda runs: sorted(r["summary"]["throughput"]["requests_per_s"] for r in runs)[len(runs) // 2]
        base = [load(p) for p in (ROOT / "results/chat-rag-mix").glob("round-robin-r*.json")]
        self.assertAlmostEqual(rate(self.runs) / rate(base), 1.5, delta=0.08)

    def test_what_the_readme_says_about_three_times_the_rate(self):
        wins = {(p.metric, frozenset((p.a, p.b))): {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs)}
        # the Service falls over first: every active router beat it on every latency and on goodput in every run
        for router in ("prefix-active", "precise-active", "prefix-active-p2", "precise-active-p2"):
            for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Goodput", "Prefix-cache hit rate"):
                self.assertIn((metric, router, "round-robin"), self.found)
        p50 = {m: sorted(r["summary"]["ttft_ms"]["p50"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        goodput = {m: sorted(r["summary"]["goodput"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        self.assertGreater(sum(p50["round-robin"]) / 2, 3 * sum(p50["prefix-active"]) / 2)          # 298 against 83 ms
        self.assertLess(sum(goodput["round-robin"]) / 2, 0.92)
        # the precise index keeps its tail and goodput in every run; the median goes to the estimate in seven, not eight
        for metric in ("TTFT p99", "Goodput", "RAG TTFT p95"):
            self.assertIn((metric, "precise-active", "prefix-active"), self.found)
        self.assertEqual(wins[("TTFT p50", frozenset(("precise-active", "prefix-active")))]["prefix-active"], 7)
        self.assertEqual(wins[("Prefix-cache hit rate", frozenset(("precise-active", "prefix-active")))]["precise-active"], 7)
        # prefix weight 2 buys hits and the p95 in every run and costs spread in every run; the p99 is not settled
        for metric in ("TTFT p95", "Prefix-cache hit rate", "Chat TTFT p95"):
            self.assertIn((metric, "prefix-active-p2", "prefix-active"), self.found)
        self.assertIn(("Load balance", "prefix-active", "prefix-active-p2"), self.found)
        self.assertNotIn("TTFT p99", {f[0] for f in self.found if {f[1], f[2]} == {"prefix-active", "prefix-active-p2"}})


class SpeedupFourResultsTests(_OneRunDataset, unittest.TestCase):
    """The trace at four times its rate: the pods saturate, and the question is what survives of the routers' differences."""
    DIR, REPORT_TITLE = "speedup-4", "speedup-4 (chat-rag-mix)"
    MODES_HERE = ("round-robin", "prefix-active", "precise-active", "prefix-active-p2", "precise-active-p2")
    TITLE = "Four times the trace's rate: 4 simulated vLLM pods, 1,672 requests"

    def test_the_client_sent_twice_as_fast_as_every_other_dataset(self):
        rate = lambda runs: sorted(r["summary"]["throughput"]["requests_per_s"] for r in runs)[len(runs) // 2]
        base = [load(p) for p in (ROOT / "results/chat-rag-mix").glob("round-robin-r*.json")]
        self.assertAlmostEqual(rate(self.runs) / rate(base), 2.0, delta=0.12)

    def test_what_the_readme_says_about_saturation(self):
        # a router or not is what holds: every router beat the Service on every latency, goodput and hits in every
        # run; among the routers two differences held, both precise-active over prefix-active-p2: the median and the RAG p95
        routers = self.MODES_HERE[1:]
        for router in routers:
            for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Goodput", "Prefix-cache hit rate"):
                self.assertIn((metric, router, "round-robin"), self.found)
        self.assertEqual({f for f in self.found if f[1] in routers and f[2] in routers},
                         {("RAG TTFT p95", "precise-active", "prefix-active-p2"), ("TTFT p50", "precise-active", "prefix-active-p2")})
        med = lambda m, get: sorted(get(r) for r in self.runs if r["mode"] == m)[3:5]
        rr_p50 = sum(med("round-robin", lambda r: r["summary"]["ttft_ms"]["p50"])) / 2
        rr_goodput = sum(med("round-robin", lambda r: r["summary"]["goodput"])) / 2
        self.assertGreater(rr_p50, 1000)                                             # the Service's median passes a second
        self.assertLess(rr_goodput, 0.5)                                             # and half its requests miss the objective
        for router in routers:
            self.assertGreater(sum(med(router, lambda r: r["summary"]["goodput"])) / 2, 0.94)
        self.assertTrue(all(r["summary"]["client"]["kept_up"] for r in self.runs))   # the client never fell behind


class EightPodSpeedupThreeResultsTests(_OneRunDataset, unittest.TestCase):
    """Eight pods at three times the rate: a larger pool absorbs the load the four-pod cluster could not, and the
    routers' differences come back, sharper."""
    DIR, REPORT_TITLE, PODS = "eight-pods-speedup-3", "eight-pods-speedup-3 (chat-rag-mix)", 8
    MODES_HERE = ("round-robin", "prefix-active", "precise-active", "prefix-active-p2", "precise-active-p2")
    TITLE = "Eight pods at three times the trace's rate: chat-rag-mix, 1,672 requests"

    def test_the_client_sent_half_as_fast_again_as_the_two_times_datasets(self):
        rate = lambda runs: sorted(r["summary"]["throughput"]["requests_per_s"] for r in runs)[len(runs) // 2]
        base = [load(p) for p in (ROOT / "results/eight-pods").glob("round-robin-r*.json")]
        self.assertAlmostEqual(rate(self.runs) / rate(base), 1.5, delta=0.08)

    def test_what_the_readme_says_about_eight_pods_under_load(self):
        # eight pods absorb the rate: the Service keeps 99.5% goodput here, where four pods gave it 90%
        goodput = {m: sorted(r["summary"]["goodput"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        self.assertGreater(sum(goodput["round-robin"]) / 2, 0.99)
        for router in self.MODES_HERE[1:]:
            for metric in ("TTFT p50", "TTFT p95", "TTFT p99", "Prefix-cache hit rate"):
                self.assertIn((metric, router, "round-robin"), self.found)
        # prefix weight 2 buys hits, p95, p99 and every kind's p95 in every run, and costs spread in every run
        for metric in ("TTFT p95", "TTFT p99", "Prefix-cache hit rate", "Chat TTFT p95", "RAG TTFT p95", "One-off TTFT p95"):
            self.assertIn((metric, "prefix-active-p2", "prefix-active"), self.found)
        self.assertIn(("Load balance", "prefix-active", "prefix-active-p2"), self.found)
        # the real picture on the weight-2 router: best p99 and goodput of any router, and it spreads the pile-up, for
        # fewer hits and a slower median, all in every run; the p95 between the two was not settled
        for metric in ("TTFT p99", "Goodput", "Load balance"):
            self.assertIn((metric, "precise-active-p2", "prefix-active-p2"), self.found)
        for metric in ("TTFT p50", "Prefix-cache hit rate"):
            self.assertIn((metric, "prefix-active-p2", "precise-active-p2"), self.found)
        self.assertNotIn("TTFT p95", {f[0] for f in self.found if {f[1], f[2]} == {"prefix-active-p2", "precise-active-p2"}})
        self.assertIn(("TTFT p99", "precise-active-p2", "precise-active"), self.found)
        # at weight 1 the precise index keeps goodput and loses the median in every run; the p99 did not hold here
        self.assertIn(("Goodput", "precise-active", "prefix-active"), self.found)
        self.assertIn(("TTFT p50", "prefix-active", "precise-active"), self.found)
        self.assertNotIn(("TTFT p99", "precise-active", "prefix-active"), self.found)
        balance = {m: sorted(r["pods"]["balance"] for r in self.runs if r["mode"] == m)[3:5] for m in self.MODES_HERE}
        self.assertLess(sum(balance["prefix-active-p2"]) / 2, 0.66)
        self.assertGreater(sum(balance["precise-active-p2"]) / 2, 0.69)


class OneOffHeavyResultsTests(_OneRunDataset, unittest.TestCase):
    """The control: a trace where almost nothing repeats. Which gains survive without a cache to find?"""
    DIR, REPORT_TITLE, TRACE = "one-off-heavy", None, "one-off-heavy"
    MODES_HERE = ("round-robin", "load-aware", "prefix-aware", "router-default", "prefix-active", "prefix-active-p2")
    TITLE = "one-off-heavy, the control: 4 simulated vLLM pods, 1,472 requests that mostly share nothing"

    def test_what_the_readme_says_about_the_control(self):
        for r in self.runs:
            self.assertLess(r["pods"]["prefix_cache_hit_rate"], 0.05)              # 3 to 4%: nothing to find
        for winner in ("router-default", "prefix-active", "prefix-active-p2"):
            for base in ("round-robin", "load-aware"):
                for metric in ("TTFT p50", "TTFT p95"):
                    self.assertIn((metric, winner, base), self.found)
                if (winner, base) != ("router-default", "load-aware"):
                    self.assertIn(("TTFT p99", winner, base), self.found)
        p99 = {p.a: p.a_better, p.b: p.b_better} if (p := next(p for p in pairs(self.runs) if p.metric == "TTFT p99" and {p.a, p.b} == {"router-default", "load-aware"})) else {}
        self.assertEqual(p99["router-default"], 7)                                   # "seven of eight"
        readme = " ".join((ROOT / "README.md").read_text().split())                  # so neither "everywhere" nor "on every latency"
        self.assertNotIn("the three rescaled routers beat it everywhere", readme)
        self.assertNotIn("still beat round-robin and load-aware on every latency", readme)
        self.assertIn("| Done: the rescaled routers still beat round-robin and load-aware on median and p95 in every run, eight runs |", readme)
        for metric in ("TTFT p95", "TTFT p99"):
            self.assertIn((metric, "load-aware", "round-robin"), self.found)
        wins = {p.metric: {p.a: p.a_better, p.b: p.b_better} for p in pairs(self.runs) if {p.a, p.b} == {"round-robin", "load-aware"}}
        self.assertEqual(wins["TTFT p50"]["load-aware"], 5)
        for even in ("round-robin", "load-aware"):
            self.assertIn(("Load balance", even, "prefix-aware"), self.found)
            self.assertEqual({f[0] for f in self.found if {f[1], f[2]} == {even, "prefix-aware"}} - {"Load balance", "Prefix-cache hit rate"}, set())
        self.assertEqual({f for f in self.found if f[0] == "Goodput"}, set())
