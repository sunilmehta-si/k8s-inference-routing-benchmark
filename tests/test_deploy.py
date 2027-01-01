import json
import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
KNOWN_PLUGINS = {
    "single-profile-handler",
    "decode-filter",
    "max-score-picker",
    "prefix-cache-scorer",
    "load-aware-scorer",
    "queue-scorer",
    "running-requests-size-scorer",
    "active-request-scorer",
    "kv-cache-utilization-scorer",
    "token-producer",
    "endpoint-notification-source",
    "precise-prefix-cache-producer",
}
# Modes that are prefix-load-aware with the load-aware scorer swapped for another of the router's load scorers.
SWAPPED_LOAD_SCORERS = {"prefix-queue": "queue-scorer", "prefix-running": "running-requests-size-scorer",
                        "prefix-active": "active-request-scorer"}
# Plugins that feed the scorers rather than score: they are declared but never appear in the scheduling profile.
NON_PROFILE_PLUGINS = {"single-profile-handler", "token-producer", "endpoint-notification-source",
                       "precise-prefix-cache-producer"}
# Modes that are the approximate prefix router of the same name with the picker's estimate replaced by the pods'
# real cache contents, read from their KV-cache events.
PRECISE_COUNTERPARTS = {"precise-aware": "prefix-aware", "precise-active": "prefix-active",
                        "precise-queue": "prefix-queue", "precise-active-p2": "prefix-active-p2"}


def versions() -> dict[str, str]:
    out = {}
    for line in (ROOT / "deploy/versions.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out[key] = value
    return out


class VersionsTests(unittest.TestCase):
    def test_every_image_by_digest_and_every_download_by_checksum(self):
        v = versions()
        for key in ("SIM_IMAGE", "RENDER_IMAGE", "EPP_IMAGE", "ENVOY_IMAGE", "PYTHON_IMAGE"):
            with self.subTest(key=key):
                self.assertRegex(v[key], DIGEST)
        for key in ("GIE_CRDS_SHA256", "HELM_SHA256_LINUX_AMD64", "KIND_SHA256_LINUX_AMD64"):
            self.assertRegex(v[key], r"^[0-9a-f]{64}$")
        self.assertRegex(v["ROUTER_COMMIT"], r"^[0-9a-f]{40}$")
        self.assertIn(f":{v['ROUTER_VERSION']}@", v["EPP_IMAGE"])                    # chart and image from one release
        self.assertEqual(v["KIND_CONTEXT"], "kind-irb")
        self.assertIn(f"ARG PYTHON_IMAGE={v['PYTHON_IMAGE']}\n", (ROOT / "Dockerfile").read_text())


class ModelServerTests(unittest.TestCase):
    def setUp(self):
        self.docs = [d for d in yaml.safe_load_all((ROOT / "deploy/model-servers.yaml").read_text()) if d]

    def test_simulated_vllm_with_a_prefix_cache_and_per_token_prefill(self):
        cm = next(d for d in self.docs if d["kind"] == "ConfigMap")
        cfg = yaml.safe_load(cm["data"]["config.yaml"])
        self.assertTrue(cfg["enable-kvcache"])
        self.assertEqual(cfg["latency-calculator"], "per-token")         # prefill cost scales with uncached tokens
        self.assertGreater(cfg["max-model-len"], 2700 * 1.5)                # the longest prompts, with headroom
        sim = next(d for d in self.docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "sim")
        args = sim["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("http://render.irb.svc:8082", args)
        self.assertEqual(sim["spec"]["template"]["metadata"]["labels"], {"app": "sim"})

    def test_every_pod_publishes_its_cache_events_for_the_precise_prefix_router(self):
        # The precise prefix-cache producer subscribes to tcp://<pod IP>:5557 and expects the topic kv@<ip>:<port>@<model>,
        # which the simulator builds from POD_IP and its serving port. A publisher that dials instead of binding
        # would never be reached, and without POD_IP the simulator refuses to start its cache.
        cm = next(d for d in self.docs if d["kind"] == "ConfigMap")
        cfg = yaml.safe_load(cm["data"]["config.yaml"])
        self.assertEqual(cfg["zmq-endpoint"], "tcp://*:5557")
        self.assertEqual(cfg["block-size"], 16)
        sim = next(d for d in self.docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "sim")
        container = sim["spec"]["template"]["spec"]["containers"][0]
        self.assertIn({"name": "kv-events", "containerPort": 5557}, container["ports"])
        pod_ip = next(e for e in container["env"] if e["name"] == "POD_IP")
        self.assertEqual(pod_ip["valueFrom"]["fieldRef"]["fieldPath"], "status.podIP")

    def test_eight_pods_and_the_router_fit_a_four_cpu_runner(self):
        # kube-system on a kind node asks for about a CPU; everything the benchmark adds must fit in the other three
        def millicores(value):
            return int(value[:-1]) if value.endswith("m") else int(float(value) * 1000)
        text = (ROOT / "deploy/model-servers.yaml").read_text().replace("${RENDER_CPU}", "500m")   # the script's default
        docs = [d for d in yaml.safe_load_all(text) if d and d.get("kind") == "Deployment"]
        requests = {d["metadata"]["name"]: millicores(d["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"])
                    for d in docs}
        router = yaml.safe_load((ROOT / "deploy/router/common.yaml").read_text())["router"]
        epp = millicores(router["epp"]["resources"]["requests"]["cpu"])
        proxy = millicores(router["proxy"]["resources"]["requests"]["cpu"])
        self.assertLessEqual(requests["render"] + 8 * requests["sim"] + epp + proxy, 3000)

    def test_the_load_client_fails_fast_when_it_cannot_be_scheduled(self):
        # render_cpu=1500m left the client Pending: 1500 + 4 x 100 + 500 + 250 + the client's 500 exceeded the runner's
        # allocatable CPU, and sixteen jobs waited 45 minutes to say nothing. The script now gives it two minutes.
        run = (ROOT / "scripts/run.sh").read_text()
        self.assertIn('[ "$phase" != "Pending" ] && break', run)
        self.assertIn('describe pods -l job-name="$job"', run)
        self.assertIn("Allocated resources", run)
        self.assertLess(run.index("did not start within two minutes"), run.index("Wait for the Job to finish"))

    def test_the_render_server_outlasts_the_simulators_idle_connections(self):
        render = next(d for d in self.docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "render")
        env = {e["name"]: e["value"] for e in render["spec"]["template"]["spec"]["containers"][0]["env"]}
        # Go's http.DefaultTransport keeps idle connections 90 s; vLLM's default of 5 s made one request in a run
        # fail with a broken pipe when a simulator reused a connection the render server had just closed.
        self.assertGreater(int(env["VLLM_HTTP_TIMEOUT_KEEP_ALIVE"]), 90)

    def test_the_render_server_can_run_without_a_passwd_entry(self):
        # vLLM's import calls getpass.getuser(); with no USER and no passwd entry for the UID it crashed in a loop.
        render = next(d for d in self.docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "render")
        env = {e["name"]: e["value"] for e in render["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["USER"], "vllm")
        self.assertTrue(env["TORCHINDUCTOR_CACHE_DIR"].startswith("/tmp/"))

    def test_pods_run_unprivileged(self):
        for d in self.docs:
            if d["kind"] != "Deployment":
                continue
            spec = d["spec"]["template"]["spec"]
            with self.subTest(deployment=d["metadata"]["name"]):
                self.assertTrue(spec["securityContext"]["runAsNonRoot"])
                for c in spec["containers"]:
                    self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
                    self.assertEqual(c["securityContext"]["capabilities"]["drop"], ["ALL"])
                    self.assertIn("memory", c["resources"]["limits"])


class RouterConfigTests(unittest.TestCase):
    def test_each_mode_is_one_scoring_change_on_the_same_base(self):
        common = yaml.safe_load((ROOT / "deploy/router/common.yaml").read_text())["router"]
        self.assertFalse(common["proxy"]["failOpen"])                       # a broken picker fails, never bypasses
        self.assertEqual(common["inferencePool"]["failureMode"], "FailClose")
        self.assertEqual(common["modelServers"]["matchLabels"], {"app": "sim"})
        # the namespace enforces Pod Security "restricted"; without these the chart's pods are refused
        self.assertTrue(common["epp"]["podSecurityContext"]["runAsNonRoot"])
        self.assertEqual(common["epp"]["podSecurityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        for part in (common["epp"], common["proxy"]):
            self.assertFalse(part["securityContext"]["allowPrivilegeEscalation"])
            self.assertEqual(part["securityContext"]["capabilities"]["drop"], ["ALL"])
        scorers = {}
        for path in sorted((ROOT / "deploy/router").glob("*.yaml")):
            if path.name == "common.yaml":
                continue
            epp = yaml.safe_load(path.read_text())["router"]["epp"]
            config = yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
            types = {p["type"] for p in config["plugins"]}
            with self.subTest(mode=path.stem):
                self.assertEqual(types - KNOWN_PLUGINS, set())
                profile = config["schedulingProfiles"][0]["plugins"]
                self.assertEqual({p["pluginRef"] for p in profile}, types - NON_PROFILE_PLUGINS)
            scorers[path.stem] = sorted(t for t in types if t.endswith("-scorer"))
        self.assertEqual(scorers, {"load-aware": ["load-aware-scorer"], "prefix-aware": ["prefix-cache-scorer"],
                                   "prefix-load-aware": ["load-aware-scorer", "prefix-cache-scorer"],
                                   "prefix-load-2x": ["load-aware-scorer", "prefix-cache-scorer"],
                                   "prefix-load-q8": ["load-aware-scorer", "prefix-cache-scorer"],
                                   "prefix-queue": ["prefix-cache-scorer", "queue-scorer"],
                                   "prefix-running": ["prefix-cache-scorer", "running-requests-size-scorer"],
                                   "prefix-active": ["active-request-scorer", "prefix-cache-scorer"],
                                   "router-default": ["kv-cache-utilization-scorer", "prefix-cache-scorer", "queue-scorer"],
                                   "prefix-active-p2": ["active-request-scorer", "prefix-cache-scorer"],
                                   "prefix-active-a2": ["active-request-scorer", "prefix-cache-scorer"],
                                   "precise-aware": ["prefix-cache-scorer"],
                                   "precise-active": ["active-request-scorer", "prefix-cache-scorer"],
                                   "precise-queue": ["prefix-cache-scorer", "queue-scorer"],
                                   "precise-active-spec": ["active-request-scorer", "prefix-cache-scorer"],
                                   "precise-active-p2": ["active-request-scorer", "prefix-cache-scorer"]})

    def test_each_precise_mode_is_its_counterpart_with_the_real_cache_index(self):
        def config(mode):
            epp = yaml.safe_load((ROOT / f"deploy/router/{mode}.yaml").read_text())["router"]["epp"]
            return yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
        sim = yaml.safe_load(next(d for d in yaml.safe_load_all((ROOT / "deploy/model-servers.yaml").read_text())
                                  if d and d["kind"] == "ConfigMap")["data"]["config.yaml"])
        for precise, approximate in PRECISE_COUNTERPARTS.items():
            with self.subTest(mode=precise):
                cfg, base = config(precise), config(approximate)
                plugins = {p["type"]: p.get("parameters", {}) for p in cfg["plugins"]}
                # the same scorers and weights as the counterpart; only where the prefix score comes from differs
                self.assertEqual(cfg["schedulingProfiles"], base["schedulingProfiles"])
                self.assertEqual(set(plugins) - set(p["type"] for p in base["plugins"]),
                                 {"token-producer", "endpoint-notification-source", "precise-prefix-cache-producer"})
                self.assertEqual(plugins["prefix-cache-scorer"], {"prefixMatchInfoProducerName": "precise-prefix-cache-producer"})
                # the picker hashes the pods' token ids in blocks of the pods' own size, and tokenizes on the
                # render server the pods use, so a prompt's blocks hash the same on both sides
                self.assertEqual(plugins["precise-prefix-cache-producer"]["tokenProcessorConfig"]["blockSizeTokens"], sim["block-size"])
                self.assertEqual(plugins["token-producer"], {"modelName": versions()["MODEL"], "vllm": {"url": "http://render.irb.svc:8082"}})
                # the producer learns the pods from the endpoint notifications and opens one subscriber per pod
                self.assertEqual(cfg["dataLayer"]["sources"], [{"pluginRef": "endpoint-notification-source",
                                                                "extractors": [{"pluginRef": "precise-prefix-cache-producer"}]}])

    def test_precise_active_spec_differs_from_precise_active_only_in_speculative_indexing(self):
        def config(mode):
            epp = yaml.safe_load((ROOT / f"deploy/router/{mode}.yaml").read_text())["router"]["epp"]
            return yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
        spec, base = config("precise-active-spec"), config("precise-active")
        producer = next(p for p in spec["plugins"] if p["type"] == "precise-prefix-cache-producer")
        self.assertTrue(producer["parameters"].pop("speculativeIndexing"))
        self.assertEqual(spec, base)

        def config(mode):
            epp = yaml.safe_load((ROOT / f"deploy/router/{mode}.yaml").read_text())["router"]["epp"]
            return yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
        equal, q8 = config("prefix-load-aware"), config("prefix-load-q8")
        self.assertEqual(equal["schedulingProfiles"], q8["schedulingProfiles"])
        load = next(p for p in q8["plugins"] if p["type"] == "load-aware-scorer")
        self.assertEqual(load["parameters"], {"threshold": 8})
        # the simulated pods run at most 8 requests at once (deploy/model-servers.yaml)
        sims = [d for d in yaml.safe_load_all((ROOT / "deploy/model-servers.yaml").read_text()) if d and d.get("kind") == "ConfigMap"]
        self.assertEqual(yaml.safe_load(sims[0]["data"]["config.yaml"])["max-num-seqs"], 8)
        self.assertEqual([p for p in q8["plugins"] if p["type"] != "load-aware-scorer"],
                         [p for p in equal["plugins"] if p["type"] != "load-aware-scorer"])

    def test_the_other_load_scorers_replace_load_aware_and_change_nothing_else(self):
        def config(mode):
            epp = yaml.safe_load((ROOT / f"deploy/router/{mode}.yaml").read_text())["router"]["epp"]
            return yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
        base = yaml.safe_dump(config("prefix-load-aware"))
        for mode, scorer in SWAPPED_LOAD_SCORERS.items():
            with self.subTest(mode=mode):
                self.assertEqual(yaml.safe_dump(config(mode)), base.replace("load-aware-scorer", scorer))

    def test_router_default_has_the_charts_default_weights_on_the_common_base(self):
        epp = yaml.safe_load((ROOT / "deploy/router/router-default.yaml").read_text())["router"]["epp"]
        config = yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
        weights = {p["pluginRef"]: p.get("weight") for p in config["schedulingProfiles"][0]["plugins"]}
        # config/charts/routerlib/templates/_config.yaml at ROUTER_COMMIT; the chart job re-checks it against a render
        self.assertEqual(weights, {"decode-filter": None, "queue-scorer": 2.0, "kv-cache-utilization-scorer": 2.0,
                                   "prefix-cache-scorer": 3.0, "max-score-picker": None})
        self.assertIn("router-default scores like the chart's own default", (ROOT / ".github/workflows/ci.yml").read_text())

    def test_prefix_active_variants_differ_from_prefix_active_only_in_one_weight(self):
        def profile(mode):
            epp = yaml.safe_load((ROOT / f"deploy/router/{mode}.yaml").read_text())["router"]["epp"]
            config = yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
            return config["plugins"], {p["pluginRef"]: p.get("weight") for p in config["schedulingProfiles"][0]["plugins"]}
        plugins, weights = profile("prefix-active")
        for mode, heavier in (("prefix-active-p2", "prefix-cache-scorer"), ("prefix-active-a2", "active-request-scorer")):
            with self.subTest(mode=mode):
                v_plugins, v_weights = profile(mode)
                self.assertEqual(v_plugins, plugins)
                self.assertEqual(v_weights, {**weights, heavier: 2.0})

    def test_prefix_load_2x_differs_from_prefix_load_aware_only_in_the_load_weight(self):
        def profile(mode):
            epp = yaml.safe_load((ROOT / f"deploy/router/{mode}.yaml").read_text())["router"]["epp"]
            config = yaml.safe_load(epp["pluginsCustomConfig"][epp["pluginsConfigFile"]])
            return config, {p["pluginRef"]: p.get("weight") for p in config["schedulingProfiles"][0]["plugins"]}
        equal, equal_weights = profile("prefix-load-aware")
        heavy, heavy_weights = profile("prefix-load-2x")
        self.assertEqual(equal["plugins"], heavy["plugins"])
        self.assertEqual(equal_weights, {**heavy_weights, "load-aware-scorer": 1.0})
        self.assertEqual((heavy_weights["prefix-cache-scorer"], heavy_weights["load-aware-scorer"]), (1.0, 2.0))


class ScriptTests(unittest.TestCase):
    def test_scripts_are_strict_executable_and_valid_bash(self):
        for path in sorted((ROOT / "scripts").glob("*.sh")):
            with self.subTest(script=path.name):
                text = path.read_text()
                if path.name != "lib.sh":
                    self.assertIn("set -euo pipefail", text)
                    self.assertTrue(path.stat().st_mode & 0o111, "not executable")
                subprocess.run(["bash", "-n", str(path)], check=True)

    def test_a_run_records_the_whole_description_of_its_router(self):
        # The first comment line alone was recorded, and most stop mid-sentence: "... real cache contents, read from".
        for path in sorted((ROOT / "deploy/router").glob("*.yaml")):
            if path.name == "common.yaml":
                continue
            with self.subTest(mode=path.stem):
                out = subprocess.run(["bash", "-c", f'. scripts/lib.sh && router_description {path.stem}'], cwd=ROOT,
                                     capture_output=True, text=True, check=True).stdout
                head = path.read_text().split("\n")
                expected = " ".join(l[1:].lstrip(" ") if l.startswith("# ") else l[1:]
                                    for l in head[:next(i for i, l in enumerate(head) if not l.startswith("#"))])
                self.assertEqual(out, expected)
                self.assertTrue(out.startswith(path.stem + ": "))
                self.assertTrue(out.endswith((".", "?")), out[-60:])        # a sentence, not a line cut short
        run = (ROOT / "scripts/run.sh").read_text()
        self.assertIn('--description "\\$DESCRIPTION"', run)            # read from the environment, not pasted in
        self.assertIn("{name: DESCRIPTION, value: '", run)

    def test_a_routers_description_says_what_docs_scorers_says_of_it(self):
        # run.sh records the description with every result. load-aware's said it reads running work (the scorer reads
        # the waiting queue only), precise-aware's that evicted blocks count (the index drops them, which is its point),
        # and prefix-load-q8's that the load score moves as far as the prefix score (0.5 at most, against 1).
        def description(mode):
            return subprocess.run(["bash", "-c", f". scripts/lib.sh && router_description {mode}"], cwd=ROOT,
                                  capture_output=True, text=True, check=True).stdout
        row = next(l for l in (ROOT / "docs/scorers.md").read_text().splitlines() if l.startswith("| [`load-aware-scorer`]"))
        reads, _, gap = [c.strip() for c in row.strip("|").split("|")][1:4]
        self.assertEqual((reads, gap), ("Waiting queue, scraped", "0.5"))
        self.assertNotIn("queued and running", description("load-aware"))
        self.assertIn("shortest waiting queue", description("load-aware"))
        self.assertNotIn("including blocks that were evicted", description("precise-aware"))
        self.assertIn("without the blocks it has evicted", description("precise-aware"))
        self.assertNotIn("as much as the prefix score", description("prefix-load-q8"))
        self.assertIn("0.5 down to 0", description("prefix-load-q8"))

    def test_polling_for_the_client_pod_survives_kubectl_failing_before_the_pod_exists(self):
        # kubectl exits 1 on .items[0] while the Job has no pod yet; under set -e the script used to stop there, silently
        # (cluster runs 49379210325 and 50583983852). Run run.sh's own polling lines with a kubectl that fails twice.
        import os
        import tempfile
        script = (ROOT / "scripts/run.sh").read_text()
        phase = next(l for l in script.splitlines() if l.strip().startswith('phase="$(kubectl'))
        state = next(l for l in script.splitlines() if l.strip().startswith('state="$(kubectl'))
        with tempfile.TemporaryDirectory() as d:
            kubectl = Path(d, "kubectl")
            kubectl.write_text('#!/bin/sh\nn=$(cat "$0.n" 2>/dev/null || echo 0); echo $((n + 1)) > "$0.n"\n'
                               '[ "$n" -ge 2 ] && echo Running && exit 0\necho "array index out of bounds" >&2; exit 1\n')
            kubectl.chmod(0o755)
            env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "NS": "irb", "job": "irb-x"}
            for line, done in ((phase, '[ -n "$phase" ] && break'), (state, '[ -n "$state" ] && break')):
                Path(d, "kubectl.n").unlink(missing_ok=True)
                loop = f"set -euo pipefail\nfor _ in 1 2 3 4; do\n{line}\n{done}\ndone\necho reached"
                out = subprocess.run(["bash", "-c", loop], env=env, capture_output=True, text=True)
                self.assertEqual((out.returncode, out.stdout.strip()), (0, "reached"), line)

    def fake_commands(self, folder: str, **bodies: str) -> dict:
        """An environment whose PATH starts with these commands, each a shell script."""
        import os
        for name, body in bodies.items():
            path = Path(folder, name)
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)
        return {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}"}

    def test_the_shared_settings_are_not_a_router_that_can_be_installed(self):
        # The usage line and the Makefile say any file but common.yaml, and common was accepted: the chart came up with
        # its own default scoring, and the run would have been recorded as a router called common.
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = self.fake_commands(d, kubectl="echo kind-irb\n", git="echo reached git >&2; exit 1\n", helm="exit 1\n")
            for mode in ("common", "no-such-router"):
                with self.subTest(mode=mode):
                    out = subprocess.run([str(ROOT / "scripts/install-router.sh"), mode], env=env, capture_output=True, text=True)
                    self.assertEqual(out.returncode, 2, out.stderr)
                    self.assertIn(f"no router configuration deploy/router/{mode}.yaml", out.stderr)
                    out = subprocess.run([str(ROOT / "scripts/run.sh"), mode, "smoke", f"{d}/out"], env=env, capture_output=True, text=True)
                    self.assertEqual(out.returncode, 2, out.stderr)
                    self.assertIn(f"no router configuration deploy/router/{mode}.yaml", out.stderr)
            out = subprocess.run([str(ROOT / "scripts/install-router.sh"), "prefix-active"], env=env, capture_output=True, text=True)
            self.assertIn("reached git", out.stderr)                              # a real one goes on to the chart

    def test_a_run_records_the_render_cpu_the_cluster_has(self):
        # deploy-servers.sh takes RENDER_CPU from its environment and run.sh took it from its own: run by hand as two
        # commands, a render server at 1000m was recorded as 500m and compared with runs at 500m.
        import os
        import sys
        import tempfile
        script = (ROOT / "scripts/run.sh").read_text()
        block = script[script.index('replicas="$(kubectl'):script.index('job="irb-$mode"')]
        with tempfile.TemporaryDirectory() as d:
            for given, recorded in (("1", "1000m"), ("500m", "500m"), ("1500m", "1500m"), ("2", "2000m")):
                env = self.fake_commands(d, kubectl=f'case "$*" in *"deployment sim"*) echo 4 ;; *"deployment render"*) echo {given} ;; esac\n',
                                         python3=f'exec "{sys.executable}" "$@"\n')
                env = {**env, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
                env.pop("RENDER_CPU", None)
                with self.subTest(given=given):
                    out = subprocess.run(["bash", "-c", f'set -euo pipefail\n. scripts/lib.sh\n{block}\nprintf %s "$cluster"'],
                                         cwd=ROOT, env=env, capture_output=True, text=True)
                    self.assertEqual(out.returncode, 0, out.stderr)
                    server = json.loads(out.stdout)["model_server"]
                    self.assertEqual((server["render_cpu"], server["replicas"]), (recorded, 4))

    def deploy_servers(self, folder: str, ready: str, first: str = "") -> tuple[subprocess.CompletedProcess, str]:
        """deploy-servers.sh 4 against a kubectl that logs its arguments and reports these ready flags, one per pod;
        first is a case of its own to try before those, as `pattern) commands ;;`."""
        import os
        import sys
        log = Path(folder, "calls")
        log.write_text("")
        env = self.fake_commands(folder, kubectl=f'printf "%s\\n" "$*" >> "{log}"\ncase "$*" in {first} *current-context) echo kind-irb ;; '
                                                 f'*"jsonpath={{range"*) printf "{ready}" ;; *"apply -f -") cat >/dev/null ;; esac\n',
                                 envsubst="exec cat\n", python3=f'exec "{sys.executable}" "$@"\n')
        env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
        out = subprocess.run([str(ROOT / "scripts/deploy-servers.sh"), "4"], env=env, capture_output=True, text=True)
        return out, log.read_text()

    def test_the_old_model_servers_are_gone_before_new_ones_start(self):
        # `kubectl delete --wait` returns once the Deployment is gone; its pods are collected in the background, up to 30
        # seconds later. A second `make cluster` counted them too ("only 8 of 4 are ready") or scraped their caches.
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            out, calls = self.deploy_servers(d, "true\\n" * 4)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("model servers ready: 4", out.stdout)
            delete = next(c for c in calls.splitlines() if "delete deployment sim" in c)
            self.assertIn("--cascade=foreground", delete)
            self.assertIn("--wait=true", delete)

    def test_old_model_servers_that_could_not_be_deleted_stop_the_deployment(self):
        # The delete's failure was thrown away with its message. The Deployment then stayed, the apply changed nothing, and
        # the script said "model servers ready" of the last router's pods, with that router's prompts in their caches.
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            out, calls = self.deploy_servers(d, "true\\n" * 4, first='*"delete deployment sim"*) echo "error: the server was unable to answer" >&2; exit 1 ;;')
            self.assertNotEqual(out.returncode, 0)
            self.assertNotIn("model servers ready", out.stdout)
            self.assertIn("the server was unable to answer", out.stderr)
            self.assertNotIn("apply", calls)
            self.assertIn("--ignore-not-found", next(c for c in calls.splitlines() if "delete deployment sim" in c))  # the first time is no failure

    def test_no_ready_model_server_is_reported(self):
        # `grep -c` prints 0 and exits 1 when nothing matches: under set -e the script ended there without a word.
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            for ready, count in (("false\\n" * 4, 0), ("true\\nfalse\\n", 1)):
                with self.subTest(count=count):
                    out, _ = self.deploy_servers(d, ready)
                    self.assertEqual(out.returncode, 1)
                    self.assertIn(f"only {count} of 4 model servers are ready", out.stderr)

    def test_model_servers_are_counted_only_after_every_pod_reports_ready(self):
        script = (ROOT / "scripts/deploy-servers.sh").read_text()
        rollout = script.index("rollout status deployment/sim")
        wait = script.index("wait --for=condition=Ready pod -l app=sim")
        count = script.index('ready="$(kubectl')
        self.assertLess(rollout, wait)
        self.assertLess(wait, count)

    def test_every_cluster_script_refuses_other_contexts(self):
        for path in sorted((ROOT / "scripts").glob("*.sh")):
            if path.name in ("lib.sh", "cluster-up.sh"):
                continue
            with self.subTest(script=path.name):
                self.assertIn("require_context", path.read_text())

    def test_guard_refuses_any_other_context(self):
        script = f'. "{ROOT}/scripts/lib.sh"; kubectl() {{ echo gke_prod_cluster; }}; require_context; echo reached'
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("reached", out.stdout)
        self.assertIn("refusing to run", out.stderr)

    def test_every_command_after_the_check_names_the_benchmarks_context(self):
        # The context was checked once, and every later command used whichever was current: switching kubectl to another
        # cluster in a second terminal during the render server's rollout (up to 15 minutes) sent the apply there.
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            out, calls = self.deploy_servers(d, "true\\n" * 4)
            self.assertEqual(out.returncode, 0, out.stderr)
            check, *rest = calls.splitlines()
            self.assertEqual(check, "config current-context")
            self.assertTrue(any("apply -f -" in c for c in rest))
            for call in rest:
                self.assertTrue(call.startswith("--context kind-irb "), call)
            log = Path(d, "helm-calls")
            env = self.fake_commands(d, kubectl="echo kind-irb\n", helm=f'echo "$*" >> "{log}"\n',
                                     git='case "$*" in *rev-parse*) . ./deploy/versions.env; echo "$ROUTER_COMMIT" ;; esac\n')
            out = subprocess.run([str(ROOT / "scripts/install-router.sh"), "prefix-active"], env=env, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            install = next(c for c in log.read_text().splitlines() if "upgrade --install" in c)
            self.assertTrue(install.startswith("--kube-context kind-irb "), install)


class WorkflowTests(unittest.TestCase):
    def test_the_cluster_workflow_runs_every_router_several_times_on_fresh_clusters(self):
        flow = yaml.safe_load((ROOT / ".github/workflows/cluster.yml").read_text())
        run = flow["jobs"]["run"]
        self.assertIn("[1, 2, 3]", run["strategy"]["matrix"]["repeat"])
        self.assertIn("github.event_name == 'push' && '[1]'", run["strategy"]["matrix"]["repeat"])   # a push runs each router once
        for name, job in flow["jobs"].items():
            self.assertNotIn("latest", str(job["runs-on"]), name)                          # the runner is pinned too
        routers = {p.stem for p in (ROOT / "deploy/router").glob("*.yaml")} - {"common"}
        default_modes = set(json.loads(flow[True]["workflow_dispatch"]["inputs"]["modes"]["default"]))
        self.assertEqual(default_modes, routers | {"round-robin"})                       # every router config runs
        chart_job = (ROOT / ".github/workflows/ci.yml").read_text()
        for router in routers:
            self.assertIn(router, chart_job)
            self.assertIn(router, run["strategy"]["matrix"]["mode"])
        self.assertIn("is not a plugin type at $ROUTER_COMMIT", chart_job)            # typos fail before a cluster run
        steps = "\n".join(s.get("run", "") for s in run["steps"])
        self.assertIn("scripts/cluster-up.sh", steps)                                  # every repeat builds its own cluster
        self.assertIn('scripts/deploy-servers.sh "$REPLICAS"', steps)                  # the pod count is a dispatch input
        self.assertEqual(flow[True]["workflow_dispatch"]["inputs"]["replicas"]["default"], "4")
        self.assertEqual(run["env"]["REPLICAS"], "${{ inputs.replicas || '4' }}")
        # the weekly schedule runs a representative subset, the same one in the matrix and in the report, all from the full list
        text = (ROOT / ".github/workflows/cluster.yml").read_text()
        lists = {m for m in re.findall(r'\["round-robin"[^\]]*\]', text)}
        full, weekly = max(lists, key=len), min(lists, key=len)
        self.assertEqual(len(lists), 2)
        self.assertTrue(set(json.loads(weekly)) < set(json.loads(full)))
        self.assertTrue({"round-robin", "prefix-active", "precise-active", "router-default"} <= set(json.loads(weekly)))
        self.assertEqual(text.count(f"github.event_name == 'schedule' && '{weekly}'"), 2)   # matrix and report agree
        # the comparison artifact's result files carry the run they came from, so a dataset is a copy, not an edit
        report = flow["jobs"]["report"]["steps"]
        compare = next(st for st in report if st.get("name") == "Compare the routers")["run"]
        self.assertIn('{run_url: $url}', compare)
        self.assertIn('$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID', compare)
        self.assertLess(compare.index("run_url"), compare.index("irb report"))
        # the render server's CPU is an input too, and a result records it so runs with different values never mix
        self.assertEqual(flow[True]["workflow_dispatch"]["inputs"]["render_cpu"]["default"], "500m")
        self.assertEqual(run["env"]["RENDER_CPU"], "${{ inputs.render_cpu || '500m' }}")
        deploy = (ROOT / "scripts/deploy-servers.sh").read_text()
        self.assertIn('export RENDER_CPU="${RENDER_CPU:-500m}"', deploy)
        self.assertIn("${RENDER_CPU}", deploy.split("envsubst", 1)[1].split("\n", 1)[0])
        self.assertIn("get deployment render -o jsonpath", (ROOT / "scripts/run.sh").read_text())
        self.assertIn("cpu: ${RENDER_CPU}", (ROOT / "deploy/model-servers.yaml").read_text())
        self.assertIn('scripts/run.sh "$MODE" "$WORKLOAD" out "$SPEEDUP" "$REPEAT"', steps)
        uploads = [s["with"]["name"] for s in run["steps"] if "upload-artifact" in s.get("uses", "")]
        self.assertEqual(uploads, ["result-${{ matrix.mode }}-r${{ matrix.repeat }}"])  # repeats don't overwrite each other
        script = (ROOT / "scripts/run.sh").read_text()
        self.assertIn('name="$mode-r$repeat"', script)
        self.assertIn("--repeat $repeat", script)
        report = "\n".join(s.get("run", "") for s in flow["jobs"]["report"]["steps"])
        self.assertIn('-r*.json', report)
        # the report compares exactly the routers the matrix ran
        compare = next(s for s in flow["jobs"]["report"]["steps"] if s.get("name") == "Compare the routers")
        matrix_modes = run["strategy"]["matrix"]["mode"]
        self.assertEqual("${{ fromJSON(" + compare["env"]["MODES"][4:-3] + ") }}", matrix_modes)
        self.assertIn('jq -r \'.[]\' <<<"$MODES"', compare["run"])
        # pyyaml reads the key `on` as True; docs and results pushes must not cancel a run that takes most of an hour
        self.assertEqual(flow[True]["push"]["paths-ignore"], ["**.md", "docs/**", "results/**"])
        # and a push must never cancel a dispatched experiment: the two are different concurrency groups
        self.assertIn("${{ github.event_name }}", flow["concurrency"]["group"])
        self.assertEqual(flow["concurrency"]["cancel-in-progress"], "${{ github.event_name != 'workflow_dispatch' }}")

    def test_pull_requests_build_the_load_client_image_and_generate_the_pinned_trace_in_it(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["client-image"]["steps"]
        script = "\n".join(step.get("run", "") for step in steps)
        self.assertIn('--build-arg "PYTHON_IMAGE=${PYTHON_IMAGE}"', script)       # the base scripts/cluster-up.sh uses
        self.assertIn("trace generate workloads/chat-rag-mix.yaml", script)
        self.assertIn('"chat-rag-mix": "sha256:', script)                     # compared with the pinned fingerprint
        self.assertIn('"chat-rag-mix": "sha256:', (ROOT / "tests/test_reproducible.py").read_text())

    def test_the_load_client_image_installs_only_hash_locked_packages(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertIn("pip install --no-cache-dir --require-hashes --no-deps -r requirements-client.txt", dockerfile)
        self.assertIn("pip install --no-cache-dir --no-deps --no-build-isolation .", dockerfile)
        self.assertEqual(dockerfile.count("pip install"), 2)
        lock = (ROOT / "requirements-client.txt").read_text()
        pins = dict(re.findall(r"^([a-z0-9_-]+)==(\S+) ", lock, re.M))
        self.assertEqual(set(pins), {"pyyaml", "setuptools"})
        for name, block in re.findall(r"^([a-z0-9_-]+)==(.*?)(?=^[a-z]|\Z)", lock, re.M | re.S):
            with self.subTest(pin=name):
                self.assertRegex(block, r"--hash=sha256:[0-9a-f]{64}")
        # what pyproject asks for, the lock gives
        project = (ROOT / "pyproject.toml").read_text()
        self.assertIn('dependencies = ["PyYAML>=6.0"]', project)
        self.assertIn('requires = ["setuptools>=68"]', project)
        self.assertGreaterEqual(tuple(map(int, pins["setuptools"].split("."))), (77,))      # license = "MIT" needs 77

    def test_workflows_run_bash_with_pipefail_and_read_only_tokens(self):
        flows = sorted((ROOT / ".github/workflows").glob("*.yml"))
        self.assertTrue(flows)
        for path in flows:
            flow = yaml.safe_load(path.read_text())
            with self.subTest(workflow=path.name):
                self.assertEqual(flow["defaults"]["run"]["shell"], "bash")
                self.assertEqual(flow["permissions"], {"contents": "read"})
                for job in flow["jobs"].values():
                    for step in job["steps"]:
                        if "uses" in step and not step["uses"].startswith("./"):
                            self.assertRegex(step["uses"], r"@[0-9a-f]{40}( |$)", step["uses"])
