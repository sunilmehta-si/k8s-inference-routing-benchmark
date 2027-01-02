import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from inference_routing_bench import __version__, client
from inference_routing_bench.cli import main
from inference_routing_bench.results import ResultsError, load

from .fakes import start

ROOT = Path(__file__).resolve().parents[1]


def quiet(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.d = Path(self.dir.name)
        self.server, self.url = start()
        spec = self.d / "tiny.yaml"
        spec.write_text("name: tiny\nseed: 3\nduration_s: 4\nmax_tokens: [3, 5]\ntenants:\n"
                        "  - name: t\n    system_prompt_words: 20\n"
                        "    rag: {queries_per_minute: 240, documents: 2, document_words: [30, 40], question_words: [3, 5]}\n")
        self.trace = self.d / "tiny.jsonl"
        code, _, err = quiet(["trace", "generate", str(spec), "-o", str(self.trace)])
        self.assertEqual(code, 0, err)

    def tearDown(self):
        self.server.shutdown()
        self.dir.cleanup()

    def test_generate_stats_run_report_and_chart_end_to_end(self):
        code, out, _ = quiet(["trace", "stats", str(self.trace)])
        self.assertEqual(code, 0)
        n = json.loads(out)["requests"]
        self.assertGreater(n, 5)
        runs = []
        for mode in ("round-robin", "prefix-aware"):
            path = self.d / f"{mode}.json"
            code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", mode,
                                  "--speedup", "4", "--scrape", f"pod-0={self.url}/metrics", "--raw", str(self.d / f"{mode}.jsonl"),
                                  "-o", str(path)])
            self.assertEqual(code, 0, err)
            self.assertIn("prefix-cache hits", err)
            runs.append(path)
        run = load(runs[0])
        self.assertEqual((run["mode"], run["trace"]["requests"], run["summary"]["ok"]), ("round-robin", n, n))
        self.assertEqual(run["pods"]["requests_served"], n)
        self.assertEqual(run["tool_version"], __version__)
        self.assertEqual(len((self.d / "round-robin.jsonl").read_text().splitlines()), n)
        code, out, _ = quiet(["report", *map(str, runs), "--title", "tiny"])
        self.assertEqual(code, 0)
        self.assertIn("| Metric | round-robin | prefix-aware |", out)
        self.assertIn("Prefix-cache hit rate", out)
        self.assertIn("**TTFT p95 by kind of traffic (ms)**", out)
        self.assertNotRegex(out.split("by kind of traffic")[1], r"\d\.\d")              # whole milliseconds
        code, _, _ = quiet(["chart", *map(str, runs), "--title", "tiny", "-o", str(self.d / "c.svg")])
        self.assertEqual(code, 0)
        self.assertIn("Load balance", (self.d / "c.svg").read_text())              # the spread column, beside the hits
        self.assertTrue((self.d / "c.svg").read_text().startswith("<svg"))

    def test_results_from_different_traces_or_duplicate_routers_are_not_compared(self):
        path = self.d / "a.json"
        quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "a", "--speedup", "8", "-o", str(path)])
        other = json.loads(path.read_text())
        other["trace"]["fingerprint"] = "sha256:" + "0" * 64
        other["mode"] = "b"
        (self.d / "b.json").write_text(json.dumps(other))
        code, _, err = quiet(["report", str(path), str(self.d / "b.json")])
        self.assertEqual(code, 2)
        self.assertIn("different traces", err)
        code, _, err = quiet(["report", str(path), str(path)])
        self.assertIn("more than one result for the same router and repeat", err)
        (self.d / "old.json").write_text(json.dumps({**other, "schema": 0}))
        with self.assertRaisesRegex(ResultsError, "schema"):
            load(self.d / "old.json")

    def test_a_json_file_that_is_not_a_result_is_refused_by_name(self):
        # `irb report runs/*.json` also picks up whatever else is in the folder. A file holding a list (the one
        # `irb versions --json` writes) or null was an AttributeError traceback from report, compare and chart.
        path = self.d / "a.json"
        quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "a", "--speedup", "8", "-o", str(path)])
        good = json.loads(path.read_text())
        other = self.d / "versions.json"
        for content, message in (("[{\"name\": \"KIND_VERSION\"}]", "versions.json: not a result: a JSON list"),
                                 ("null", "versions.json: not a result: a JSON null"),
                                 (json.dumps({**good, "summary": "fast"}), "versions.json: 'summary' is not an object"),
                                 (json.dumps({**good, "trace": [1]}), "versions.json: 'trace' is not an object")):
            other.write_text(content)
            for command in (["report"], ["compare"], ["chart", "--title", "t", "-o", str(self.d / "c.svg")]):
                with self.subTest(content=content[:20], command=command[0]):
                    code, _, err = quiet([command[0], str(path), str(other), *command[1:]])
                    self.assertEqual(code, 2, err)
                    self.assertIn(message, err)

    def test_a_result_without_the_fields_the_reports_read_is_refused_by_name(self):
        # Only the three sections were checked. A result cut down to what someone needed (jq 'del(.summary.tpot_ms)'), or
        # with "cluster": null, was a KeyError or AttributeError traceback that did not say which of the files it was.
        path = self.d / "a.json"
        quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "a", "--speedup", "8", "-o", str(path)])
        good = json.loads(path.read_text())
        other = self.d / "b.json"
        summary, rag = good["summary"], good["by_kind"]["rag"]
        for change, message in (({"trace": {"name": "t"}}, "b.json: missing 'trace.fingerprint'"),
                                ({"summary": {k: v for k, v in summary.items() if k != "tpot_ms"}}, "b.json: missing 'summary.tpot_ms.p50'"),
                                ({"summary": {**summary, "ttft_ms": 5}}, "b.json: missing 'summary.ttft_ms.p50'"),
                                ({"by_kind": {"rag": {**rag, "ttft_ms": {}}}}, "b.json: missing 'by_kind.rag.ttft_ms.p95'"),
                                ({"pods": [1]}, "b.json: 'pods' is not an object"),
                                ({"cluster": "kind"}, "b.json: 'cluster' is not an object")):
            other.write_text(json.dumps({**good, "mode": "b", **change}))
            for command in (["report"], ["compare"], ["chart", "--title", "t", "-o", str(self.d / "c.svg")]):
                with self.subTest(change=message, command=command[0]):
                    code, _, err = quiet([command[0], str(path), str(other), *command[1:]])
                    self.assertEqual(code, 2, err)
                    self.assertIn(message, err)
        other.write_text(json.dumps({**good, "mode": "b", "cluster": None, "pods": None, "replay": None}))    # not recorded
        self.assertEqual(quiet(["report", str(path), str(other)])[0], 0)

    def test_a_cluster_described_in_other_words_can_be_reported(self):
        # --cluster takes any JSON object and stores it. One whose model_server is a sentence, or whose router is an
        # object, was accepted by irb run and then a traceback from every report of the finished run.
        path, other, cluster = self.d / "a.json", self.d / "b.json", self.d / "cluster.json"
        for described in ({"model_server": "vLLM 0.34 on four H100"}, {"model_server": None},
                          {"router": {"name": "envoy", "version": "1.40"}}):
            cluster.write_text(json.dumps(described))
            quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "a", "--speedup", "8",
                   "--cluster", str(cluster), "-o", str(path)])
            run = json.loads(path.read_text())
            other.write_text(json.dumps({**run, "mode": "b"}))
            for command in (["report"], ["compare"], ["chart", "--title", "t", "-o", str(self.d / "c.svg")]):
                with self.subTest(cluster=described, command=command[0]):
                    self.assertEqual(quiet([command[0], str(path), str(other), *command[1:]])[0], 0)
        other.write_text(json.dumps({**run, "mode": "b", "cluster": {"router": {"name": "envoy", "version": "1.41"}}}))
        code, _, err = quiet(["report", str(path), str(other)])                            # still two different releases
        self.assertEqual(code, 2)
        self.assertIn("different llm-d Router releases", err)

    def test_repeats_of_a_router_are_reported_as_median_and_range(self):
        paths = []
        for n, (p50, p95) in enumerate([(100.0, 700.0), (140.0, 900.0), (120.0, 650.0)], start=1):
            path = self.d / f"rr-r{n}.json"
            if n == 1:
                code, _, _ = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "rr",
                                    "--repeat", "1", "--speedup", "8", "-o", str(path)])
                self.assertEqual(code, 0)
                base = json.loads(path.read_text())
                self.assertEqual(base["repeat"], 1)
            run = json.loads(json.dumps(base))
            run["repeat"] = n
            run["summary"]["ttft_ms"]["p50"], run["summary"]["ttft_ms"]["p95"] = p50, p95
            path.write_text(json.dumps(run))
            paths.append(path)
        other = json.loads(json.dumps(base))
        other["mode"], other["summary"]["ttft_ms"]["p50"] = "pa", 90.0
        (self.d / "pa-r1.json").write_text(json.dumps(other))
        code, out, err = quiet(["report", *map(str, paths), str(self.d / "pa-r1.json")])
        self.assertEqual(code, 0, err)
        self.assertIn("| Metric | rr | pa |", out)                                     # one column per router, not per run
        self.assertIn("median of 1/3 runs per router", out)
        self.assertIn("| TTFT p95 (ms) <sub>lower is better</sub> | 700 <sub>(650–900)</sub> |", out)
        self.assertIn("| 120 <sub>(100–140)</sub> | **90** |", out)                       # best picked by median
        self.assertIn("None: no router was better than another in every shared run.", out)  # pa has one run
        errors = next(line for line in out.splitlines() if line.startswith("| Errors"))
        self.assertTrue(errors.endswith("| 0 | 0 |"), errors)                              # no (0–0), and a tie isn't bold
        p99 = next(line for line in out.splitlines() if line.startswith("| TTFT p99"))
        self.assertNotIn("**", p99)
        tied = json.loads(json.dumps(other))                                               # 90.2 ms reads 90, like pa's
        tied["mode"], tied["summary"]["ttft_ms"]["p50"] = "pq", 90.2
        (self.d / "pq-r1.json").write_text(json.dumps(tied))
        _, out, _ = quiet(["report", *map(str, paths), str(self.d / "pa-r1.json"), str(self.d / "pq-r1.json")])
        self.assertIn("| 120 <sub>(100–140)</sub> | **90** | **90** |", out)               # a tie for best bolds both
        code, out, _ = quiet(["compare", *map(str, paths), str(self.d / "pa-r1.json")])
        self.assertEqual(code, 0)
        self.assertIn("| TTFT p50 | rr vs pa | rr 0, pa 1 of 1 | 0 | – |", out)   # one shared run holds nothing
        code, out, _ = quiet(["compare", "--held", *map(str, paths), str(self.d / "pa-r1.json")])
        self.assertEqual(out.count("\n"), 2)                                       # header only
        code, _, _ = quiet(["chart", *map(str, paths), "--title", "t", "-o", str(self.d / "c.svg")])
        svg = (self.d / "c.svg").read_text()
        self.assertEqual(code, 0)
        self.assertIn("120 / 700", svg)
        self.assertIn("median of 3 runs per router", svg)

    def test_a_pod_that_goes_away_after_the_replay_keeps_the_measurements(self):
        pod, pod_url = start()
        replay = client.run

        def replay_then_lose_the_pod(*args, **kwargs):
            measured = replay(*args, **kwargs)
            pod.shutdown()
            pod.server_close()
            return measured

        with mock.patch.object(client, "run", side_effect=replay_then_lose_the_pod):
            code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                                  "--speedup", "8", "--scrape", f"pod-0={pod_url}/metrics", "--raw", str(self.d / "x.jsonl"),
                                  "-o", str(self.d / "x.json")])
        self.assertEqual(code, 1, err)                       # the pods' view is missing, so the run is not a clean one
        self.assertIn("keeping the measurements", err)
        run = load(self.d / "x.json")
        self.assertEqual(run["summary"]["ok"], run["trace"]["requests"])
        self.assertIsNone(run["pods"])
        self.assertIn("after the run failed", run["pods_error"])
        self.assertEqual(len((self.d / "x.jsonl").read_text().splitlines()), run["trace"]["requests"])

    def test_a_pod_whose_metrics_answer_is_cut_short_after_the_replay_keeps_the_measurements(self):
        # A body shorter than its Content-Length is http.client.IncompleteRead, which is neither an OSError nor a
        # ValueError: it passed the handler that keeps the run and ended the command in a traceback, nothing written.
        from .fakes import FakeLLM
        replay = client.run

        def replay_then_cut_the_answer(*args, **kwargs):
            measured = replay(*args, **kwargs)
            FakeLLM.metrics_cut = True
            return measured

        with mock.patch.object(client, "run", side_effect=replay_then_cut_the_answer):
            code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                                  "--speedup", "8", "--scrape", f"pod-0={self.url}/metrics", "-o", str(self.d / "x.json")])
        self.assertEqual(code, 1, err)
        self.assertIn("keeping the measurements", err)
        run = load(self.d / "x.json")
        self.assertEqual(run["summary"]["ok"], run["trace"]["requests"])
        self.assertIn("pod-0", run["pods_error"])
        self.assertIn("IncompleteRead", run["pods_error"])

    def test_a_metrics_address_that_cannot_be_read_before_the_replay_is_a_usage_error(self):
        from .fakes import FakeLLM
        FakeLLM.metrics_cut = True
        for target in (f"pod-0={self.url}/metrics", "pod-0=http://127.0.0.1:x/metrics"):      # the second: InvalidURL
            with self.subTest(target=target):
                FakeLLM.bodies.clear()
                code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                                      "--speedup", "8", "--scrape", target, "-o", str(self.d / "y.json")])
                self.assertEqual(code, 2, err)
                self.assertIn("pod-0", err)
                self.assertEqual(FakeLLM.bodies, [])                     # nothing was replayed
                self.assertFalse((self.d / "y.json").exists())

    def test_two_pods_given_the_same_name_are_refused_before_the_replay(self):
        # The second --scrape pod-0=... replaced the first: the result counted one pod, its hit rate was that pod's
        # alone and its balance a perfect 1.0, whatever the other pod had served.
        from .fakes import FakeLLM
        pod, pod_url = start()
        self.addCleanup(pod.shutdown)
        code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x", "--speedup", "8",
                              "--scrape", f"pod-0={self.url}/metrics", "--scrape", f"pod-0={pod_url}/metrics",
                              "-o", str(self.d / "x.json")])
        self.assertEqual(code, 2, err)
        self.assertIn("--scrape names 'pod-0' twice", err)
        self.assertEqual(FakeLLM.bodies, [])
        self.assertFalse((self.d / "x.json").exists())
        code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x", "--speedup", "8",
                              "--scrape", f"pod-0={self.url}/metrics", "--scrape", f"pod-1={pod_url}/metrics",
                              "-o", str(self.d / "x.json")])
        self.assertEqual(code, 0, err)
        self.assertEqual(load(self.d / "x.json")["pods"]["pods"], 2)

    def test_a_dead_endpoint_fails_the_run_and_bad_input_is_a_usage_error(self):
        code, _, err = quiet(["run", "--url", "http://127.0.0.1:9", "--model", "m", "--trace", str(self.trace), "--mode", "x",
                              "--speedup", "8", "--timeout", "2", "-o", str(self.d / "x.json")])
        self.assertEqual(code, 1)
        self.assertEqual(load(self.d / "x.json")["summary"]["ok"], 0)
        code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                              "--scrape", "nourl", "-o", str(self.d / "y.json")])
        self.assertEqual(code, 2)
        self.assertIn("--scrape wants NAME=", err)
        code, _, err = quiet(["trace", "stats", str(self.d / "missing.jsonl")])
        self.assertEqual(code, 2)

    def test_impossible_run_settings_are_refused_before_anything_is_sent(self):
        base = ["run", "--url", "http://127.0.0.1:9", "--model", "m", "--trace", str(self.trace), "--mode", "x"]
        for flag, value in (("--repeat", "0"), ("--speedup", "0"), ("--timeout", "0"), ("--ttft-slo-ms", "0"),
                            ("--ttft-slo-ms", "nan"), ("--workers", "0")):
            with self.subTest(flag=flag, value=value):
                out = self.d / f"{flag[2:]}-{value}.json"
                code, _, err = quiet(base + [flag, value, "-o", str(out)])
                self.assertEqual(code, 2, err)
                self.assertIn(flag + " must be", err)
                self.assertFalse(out.exists())                       # refused before the replay, not after it

    def test_infinite_run_settings_are_refused_before_anything_is_sent(self):
        # inf is positive, so it passed: --ttft-slo-ms inf replayed the whole trace and then could not round the
        # objective (OverflowError, nothing written), --timeout inf is no socket timeout at all (OverflowError in every
        # request), and --speedup inf wrote "speedup": Infinity, which is not JSON to jq or any other reader.
        from .fakes import FakeLLM
        base = ["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x"]
        for flag, value in (("--ttft-slo-ms", "inf"), ("--ttft-slo-ms", "1e999"), ("--timeout", "inf"), ("--speedup", "inf")):
            with self.subTest(flag=flag, value=value):
                out = self.d / f"{flag[2:]}-{value}.json"
                code, _, err = quiet(base + [flag, value, "-o", str(out)])
                self.assertEqual(code, 2, err)
                self.assertIn(flag + " must be a finite number, got inf", err)
                self.assertEqual(FakeLLM.bodies, [])
                self.assertFalse(out.exists())

    def test_a_broken_cluster_file_is_refused_before_the_replay_not_after_it(self):
        from .fakes import FakeLLM
        for content in ("{not json", "[1, 2]", None):                    # None: the file does not exist
            with self.subTest(content=content):
                path = self.d / "cluster.json"
                path.unlink(missing_ok=True)
                if content is not None:
                    path.write_text(content)
                FakeLLM.bodies.clear()
                code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                                      "--speedup", "8", "--cluster", str(path), "-o", str(self.d / "x.json")])
                self.assertEqual(code, 2, err)
                self.assertEqual(FakeLLM.bodies, [])                     # nothing was sent, so nothing was lost
                self.assertFalse((self.d / "x.json").exists())

    def test_an_output_that_cannot_be_written_is_refused_before_the_replay_not_after_it(self):
        # -o runs (the folder, not a file in it) replayed the whole trace and then failed to write: every measurement
        # lost. --raw the same way left the result written and the command failing without its summary line.
        from .fakes import FakeLLM
        folder = self.d / "runs"
        folder.mkdir()
        base = ["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x", "--speedup", "8"]
        for extra, named in ((["-o", str(folder)], "--output"),
                             (["-o", str(self.trace / "x.json")], "--output"),            # its folder is a file
                             (["-o", str(self.d / "x.json"), "--raw", str(folder)], "--raw")):
            with self.subTest(extra=extra):
                FakeLLM.bodies.clear()
                code, _, err = quiet(base + extra)
                self.assertEqual(code, 2, err)
                self.assertIn(named, err)
                self.assertEqual(FakeLLM.bodies, [])                     # nothing was sent, so nothing was lost
                self.assertFalse((self.d / "x.json").exists())

    def test_raw_and_output_naming_one_file_are_refused_before_the_replay(self):
        # The raw lines are written last, over the result: the command ended with its summary and exit 0, and the file
        # held no result that report, compare or chart can read.
        from .fakes import FakeLLM
        for raw in (self.d / "x.json", self.d / "." / "sub" / ".." / "x.json"):
            with self.subTest(raw=raw):
                FakeLLM.bodies.clear()
                code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                                      "--speedup", "8", "--raw", str(raw), "-o", str(self.d / "x.json")])
                self.assertEqual(code, 2, err)
                self.assertIn("--raw and --output are the same file", err)
                self.assertEqual(FakeLLM.bodies, [])
        code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                              "--speedup", "8", "--raw", "/dev/null", "-o", "/dev/null"])
        self.assertEqual(code, 0, err)                                   # nothing is replaced there

    def test_the_recorded_fingerprint_is_the_trace_that_was_replayed(self):
        # It was read from the path again after the replay. A pipe (--trace <(irb trace generate ...)) is empty by then:
        # every trace had the sha256 of nothing, so runs of different traces were compared. A file regenerated during
        # the replay gave the new trace's hash, and one deleted meanwhile lost the run.
        import hashlib
        import os
        import threading
        expected = "sha256:" + hashlib.sha256(self.trace.read_bytes()).hexdigest()
        pipe = self.d / "trace.pipe"
        os.mkfifo(pipe)

        def feed():
            pipe.write_bytes(self.trace.read_bytes())
            try:                                                         # a second read, if there is one, finds the pipe empty
                os.close(os.open(pipe, os.O_WRONLY))
            except OSError:
                pass
        threading.Thread(target=feed, daemon=True).start()
        base = ["run", "--url", self.url, "--model", "m", "--mode", "x", "--speedup", "8", "-o", str(self.d / "x.json")]
        code, _, err = quiet([*base, "--trace", str(pipe)])
        self.assertEqual(code, 0, err)
        self.assertEqual(load(self.d / "x.json")["trace"]["fingerprint"], expected)
        replay = client.run

        def replay_then_lose_the_trace(*args, **kwargs):
            measured = replay(*args, **kwargs)
            self.trace.unlink()
            return measured

        with mock.patch.object(client, "run", side_effect=replay_then_lose_the_trace):
            code, _, err = quiet([*base, "--trace", str(self.trace)])
        self.assertEqual(code, 0, err)
        self.assertEqual(load(self.d / "x.json")["trace"]["fingerprint"], expected)

    def test_the_raw_measurements_land_in_a_folder_that_did_not_exist(self):
        raw = self.d / "new" / "dir" / "raw.jsonl"
        code, _, err = quiet(["run", "--url", self.url, "--model", "m", "--trace", str(self.trace), "--mode", "x",
                              "--speedup", "8", "--raw", str(raw), "-o", str(self.d / "x.json")])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(raw.read_text().splitlines()), load(self.d / "x.json")["trace"]["requests"])

    def test_files_are_utf8_whatever_the_locale(self):
        # Under a Latin-1 locale the report's "–" between a range's ends could not be written: irb report emptied the file
        # it was to replace and exited 2, and irb dataset left the results without their README. A spec was read as
        # Latin-1 too, so the same spec and seed gave another trace there.
        import os
        import subprocess
        import sys
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), *filter(None, sys.path)])}
        # Python's own check for it, so the test needs no such locale installed: a file opened in the locale's encoding fails.
        strict = ["-X", "warn_default_encoding", "-W", "error::EncodingWarning"]

        def irb(*argv):
            return subprocess.run([sys.executable, *strict, "-m", "inference_routing_bench", *map(str, argv)], env=env, capture_output=True, text=True)
        runs = sorted((ROOT / "results/precise-p2").glob("*.json"))
        out = irb("report", *runs, "-o", self.d / "r.md")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("–", (self.d / "r.md").read_text(encoding="utf-8"))
        out = irb("dataset", "p2", "--from", ROOT / "results/precise-p2", "--modes", "prefix-active-p2,precise-active-p2",
                  "--title", "t", "--results-dir", self.d)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("–", (self.d / "p2/README.md").read_text(encoding="utf-8"))
        spec = self.d / "tiny.yaml"
        spec.write_text(spec.read_text().replace("- name: t", "- name: süd"), encoding="utf-8")
        out = irb("trace", "generate", spec, "-o", self.d / "s.jsonl")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads((self.d / "s.jsonl").read_text().splitlines()[0])["tenant"], "süd")

    def test_committed_workloads_generate_through_the_cli(self):
        code, out, _ = quiet(["trace", "generate", str(ROOT / "workloads/smoke.yaml")])
        self.assertEqual(code, 0)
        self.assertGreater(len(out.splitlines()), 50)


class DatasetCommandTests(unittest.TestCase):
    """`irb dataset` assembles results/<name>/ from an artifact folder the way the dataset tests expect it."""
    ROOT = Path(__file__).resolve().parents[1]

    def artifact(self, folder: Path, modes=("prefix-active-p2", "precise-active-p2"), repeats=(1, 2)):
        for mode in modes:
            for r in repeats:
                src = self.ROOT / "results/precise-p2" / f"{mode}-r{r}.json"
                run = load(src)
                run.pop("run_url", None)                      # an artifact from before the workflow stamped it
                (folder / f"{mode}-r{r}.json").write_text(json.dumps(run))

    def test_assembles_the_files_report_and_chart_in_the_stated_order(self):
        from inference_routing_bench.chart import svg
        from inference_routing_bench.report import markdown
        with tempfile.TemporaryDirectory() as d:
            src, results = Path(d) / "artifact", Path(d) / "results"
            src.mkdir(); self.artifact(src)
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(["dataset", "pair", "--from", str(src), "--modes", "precise-active-p2,prefix-active-p2",
                             "--title", "A pair", "--run-url", "https://example.test/runs/1", "--repeats", "2",
                             "--results-dir", str(results)])
            self.assertEqual(code, 0, err.getvalue())
            dest = results / "pair"
            files = sorted(p.name for p in dest.glob("*.json"))
            self.assertEqual(files, ["precise-active-p2-r1.json", "precise-active-p2-r2.json",
                                     "prefix-active-p2-r1.json", "prefix-active-p2-r2.json"])
            runs = [load(dest / f"{m}-r{r}.json") for m in ("precise-active-p2", "prefix-active-p2") for r in (1, 2)]
            self.assertEqual({r["run_url"] for r in runs}, {"https://example.test/runs/1"})
            readme = (dest / "README.md").read_text()
            self.assertEqual(readme, markdown(runs, "pair (chat-rag-mix)"))
            self.assertLess(readme.index("precise-active-p2"), readme.index("prefix-active-p2"))     # the stated order
            self.assertEqual((dest / "chart.svg").read_text(), svg(runs, "A pair"))

    def test_refuses_a_short_router_a_wrong_file_and_a_missing_run_url(self):
        with tempfile.TemporaryDirectory() as d:
            src, results = Path(d) / "artifact", Path(d) / "results"
            src.mkdir(); self.artifact(src)
            def run(*extra):
                err = io.StringIO()
                with redirect_stderr(err):
                    code = main(["dataset", "x", "--from", str(src), "--modes", "prefix-active-p2,precise-active-p2",
                                 "--title", "t", "--results-dir", str(results), *extra])
                return code, err.getvalue()
            code, err = run("--repeats", "2")
            self.assertEqual(code, 2); self.assertIn("no run_url", err)
            code, err = run("--repeats", "8", "--run-url", "https://example.test/runs/1")
            self.assertEqual(code, 2); self.assertIn("2 result files", err)
            (src / "prefix-active-p2-r2.json").write_text((src / "precise-active-p2-r2.json").read_text())
            code, err = run("--repeats", "2", "--run-url", "https://example.test/runs/1")
            self.assertEqual(code, 2); self.assertIn("holds a run of 'precise-active-p2'", err)
            self.assertFalse((results / "x").exists())                      # nothing written before the checks pass

    def test_refuses_to_leave_old_results_beside_a_reassembled_dataset(self):
        with tempfile.TemporaryDirectory() as d:
            src, results = Path(d) / "artifact", Path(d) / "results"
            src.mkdir(); self.artifact(src)
            def assemble(modes):
                err = io.StringIO()
                with redirect_stderr(err):
                    code = main(["dataset", "x", "--from", str(src), "--modes", modes, "--title", "t", "--repeats", "2",
                                 "--run-url", "https://example.test/runs/1", "--results-dir", str(results)])
                return code, err.getvalue()
            self.assertEqual(assemble("prefix-active-p2,precise-active-p2")[0], 0)
            readme = (results / "x" / "README.md").read_text()
            code, err = assemble("prefix-active-p2")                         # the same dataset, one router fewer
            self.assertEqual(code, 2)
            self.assertIn("would not replace: precise-active-p2-r1.json, precise-active-p2-r2.json", err)
            self.assertEqual((results / "x" / "README.md").read_text(), readme)       # left as it was
            self.assertEqual(assemble("prefix-active-p2,precise-active-p2")[0], 0)    # the same set again is fine

    def test_a_router_whose_name_begins_another_routers_gets_only_its_own_files(self):
        # The files were found with the pattern <mode>-r*.json, and prefix-r*.json also matches prefix-running-r1.json:
        # a dataset of `prefix` and `prefix-running` was refused for `prefix` having twice its runs.
        with tempfile.TemporaryDirectory() as d:
            src, results = Path(d) / "artifact", Path(d) / "results"
            src.mkdir()
            for source, mode in (("prefix-active-p2", "prefix"), ("precise-active-p2", "prefix-running")):
                for r in (1, 2):
                    run = load(self.ROOT / "results/precise-p2" / f"{source}-r{r}.json")
                    run["mode"] = mode
                    (src / f"{mode}-r{r}.json").write_text(json.dumps(run))
            (src / "prefix-rerun.json").write_text("{}")                  # not a <mode>-rN.json name: not a run of `prefix`
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(["dataset", "x", "--from", str(src), "--modes", "prefix,prefix-running", "--title", "t",
                             "--repeats", "2", "--results-dir", str(results)])
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(sorted(p.name for p in (results / "x").glob("*.json")),
                             ["prefix-r1.json", "prefix-r2.json", "prefix-running-r1.json", "prefix-running-r2.json"])
            self.assertIn("| Metric | prefix | prefix-running |", (results / "x" / "README.md").read_text())

    def test_a_file_whose_repeat_is_not_its_names_number_is_refused(self):
        # The copy was named after the repeat inside the file, whatever the file was called: precise-active-p2-r2.json
        # holding repeat 7 became -r7.json in the dataset, and a result with no repeat at all was a KeyError traceback.
        with tempfile.TemporaryDirectory() as d:
            src, results = Path(d) / "artifact", Path(d) / "results"
            src.mkdir(); self.artifact(src)
            def assemble():
                err = io.StringIO()
                with redirect_stderr(err):
                    code = main(["dataset", "x", "--from", str(src), "--modes", "prefix-active-p2,precise-active-p2", "--title", "t",
                                 "--repeats", "2", "--run-url", "https://example.test/runs/1", "--results-dir", str(results)])
                return code, err.getvalue()
            second = src / "precise-active-p2-r2.json"
            run = json.loads(second.read_text())
            second.write_text(json.dumps({**run, "repeat": 7}))
            code, err = assemble()
            self.assertEqual(code, 2, err)
            self.assertIn("precise-active-p2-r2.json: holds repeat 7, not 2", err)
            self.assertFalse((results / "x").exists())
            second.write_text(json.dumps({k: v for k, v in run.items() if k != "repeat"}))
            code, err = assemble()
            self.assertEqual(code, 2, err)
            self.assertIn("precise-active-p2-r2.json: holds repeat 1, not 2", err)     # no repeat reads as 1, as it does everywhere
            first = src / "precise-active-p2-r1.json"
            first.write_text(json.dumps({k: v for k, v in json.loads(first.read_text()).items() if k != "repeat"}))
            second.write_text(json.dumps(run))
            code, err = assemble()
            self.assertEqual(code, 0, err)
            self.assertEqual(load(results / "x" / "precise-active-p2-r1.json")["repeat"], 1)
