import hashlib
import re
import unittest
from pathlib import Path

from inference_routing_bench.generate import generate, load_spec
from inference_routing_bench.trace import stats

ROOT = Path(__file__).resolve().parents[1]
# sha256 of each workload's generated trace. Traces are not committed (the full one is ~17 MB); these pin them
# instead, so a change to the generator that changes the traffic shows up here, on every Python version CI runs.
FINGERPRINTS = {
    "smoke": "sha256:28c149d236ddb2b6f397456c47f7567c944f54d85bd181a0c0f5e0e13f1805f1",
    "chat-rag-mix": "sha256:bc470acc83d6afbed70a27d05517c9ff855f93e97f455fda2752a1db0fc1fada",
    "one-off-heavy": "sha256:ff889bc8f7e009d9974469fc51e66dff82512c37f1d6170e6668c10e43d96c26",
}


def trace_sha(name: str) -> str:
    reqs = generate(load_spec(ROOT / "workloads" / f"{name}.yaml"))
    return "sha256:" + hashlib.sha256("".join(r.to_json() + "\n" for r in reqs).encode()).hexdigest()


class ReproducibleTraceTests(unittest.TestCase):
    def test_every_workload_generates_its_pinned_trace(self):
        self.assertEqual(set(FINGERPRINTS), {p.stem for p in (ROOT / "workloads").glob("*.yaml")})
        for name, expected in FINGERPRINTS.items():
            with self.subTest(workload=name):
                self.assertEqual(trace_sha(name), expected)

    def test_the_documented_workload_numbers(self):
        s = stats(generate(load_spec(ROOT / "workloads/chat-rag-mix.yaml")))
        self.assertEqual(s["requests"], 1672)                                  # docs/methodology.md
        self.assertEqual(s["shared_prefix_share"], 0.856)                      # README: 86% of prompt text

    def test_the_control_workload_shares_almost_none_of_the_prefix_text(self):
        s = stats(generate(load_spec(ROOT / "workloads/one-off-heavy.yaml")))
        self.assertEqual(s["requests"], 1472)                              # the README's traces table
        self.assertEqual(round(s["rate_per_s"], 1), 4.9)
        self.assertEqual(s["shared_prefix_share"], 0.03)                   # against 0.86 for chat-rag-mix
        self.assertGreater(s["by_kind"]["single"] / s["requests"], 0.9)    # almost all one-off prompts
        self.assertNotIn("rag", s["by_kind"])


class DocumentedTraceTableTests(unittest.TestCase):
    """The README's traces table and docs/methodology.md describe both traces cell by cell; every cell is computed."""

    def facts(self, name):
        reqs = generate(load_spec(ROOT / "workloads" / f"{name}.yaml"))
        s = stats(reqs)
        words = [r.prompt_words for r in reqs]
        return {"requests": f"{s['requests']:,}", "rate": f"{s['rate_per_s']:.1f}/s",
                "shared": f"{round(s['shared_prefix_share'] * 100)}%",
                "documents": len({r.group for r in reqs if r.kind == "rag"}),
                "one_off": f"{round(s['by_kind'].get('single', 0) / s['requests'] * 100)}%",
                "words": (min(words), max(words))}

    def row(self, name):
        line = next(l for l in (ROOT / "README.md").read_text().splitlines() if l.startswith(f"| [`{name}`]"))
        return [c.strip() for c in line.strip("|").split("|")]

    def test_the_readme_traces_table(self):
        mix, control = self.facts("chat-rag-mix"), self.facts("one-off-heavy")
        _, requests, rate, repeats, shared = self.row("chat-rag-mix")
        self.assertEqual((requests, rate), (mix["requests"], mix["rate"]))
        self.assertEqual(shared, f"{mix['shared']} of prompt words")
        self.assertIn(f"{mix['documents']} documents", repeats)
        _, requests, rate, repeats, shared = self.row("one-off-heavy")
        self.assertEqual((requests, rate, shared), (control["requests"], control["rate"], control["shared"]))
        self.assertIn(f"{control['one_off']} one-off prompts", repeats)

    def test_the_methodology_workload_paragraphs(self):
        text = (ROOT / "docs/methodology.md").read_text()
        mix, control = self.facts("chat-rag-mix"), self.facts("one-off-heavy")
        low, high = mix["words"]
        self.assertIn(f"{mix['requests']} requests\n(about {mix['rate'][:-2]} a second)", text)
        # "prompts of 400 to 2,600 words": the shortest exactly, the longest to the nearest hundred
        m = re.search(r"prompts of ([\d,]+) to ([\d,]+) words", text)
        self.assertEqual(int(m.group(1).replace(",", "")), low)
        self.assertEqual(int(m.group(2).replace(",", "")), round(high, -2))
        self.assertIn(f"({control['requests']} requests), but {control['one_off']} of them one-off", text)
        self.assertIn(f"{control['shared']} of its prompt words were sent before, against {mix['shared']}", text.replace("\n", " "))

    def test_each_workload_files_own_header(self):
        # Every spec opens with a comment saying what its trace is. They said "a fifth of the shared prefix" for a trace
        # that shares 3% against 86%, "a third of the rate" for one at under a quarter, and prompts up to 2,500 words
        # where the longest has 2,619 and the methodology says 2,600.
        def header(name):
            lines = (ROOT / "workloads" / f"{name}.yaml").read_text().splitlines()
            return " ".join(line.lstrip("# ") for line in lines if line.startswith("#"))
        mix, control, smoke = self.facts("chat-rag-mix"), self.facts("one-off-heavy"), self.facts("smoke")
        low, high = mix["words"]
        self.assertIn(f"prompts of {low:,}-{round(high, -2):,} words", header("chat-rag-mix"))
        self.assertIn(f"{control['shared']} of its prompt words were sent before, against {mix['shared']}", header("one-off-heavy"))
        self.assertIn(f"{smoke['requests']} requests, {smoke['rate'][:-2]} a second against {mix['rate'][:-2]}", header("smoke"))
        self.assertEqual(round(float(mix["rate"][:-2]) / float(smoke["rate"][:-2])), 4)        # "about a quarter of the rate"
        self.assertIn("about a quarter of the rate", header("smoke"))
