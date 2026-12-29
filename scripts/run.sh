#!/usr/bin/env bash
# Replay a workload through one router from a Job inside the cluster, reading every model server's counters before
# and after, and write the result (and every request's measurements) under OUT.
# Usage: scripts/run.sh MODE WORKLOAD OUT [SPEEDUP] [REPEAT]
#   MODE      round-robin (the plain Service) or a router installed by scripts/install-router.sh
#   WORKLOAD  a spec in workloads/, e.g. chat-rag-mix
#   SPEEDUP   replay this many times faster than the trace (default 1)
#   REPEAT    which run of this router this is (default 1); results land in OUT/MODE-rREPEAT.json
set -euo pipefail
. "$(dirname "$0")/lib.sh"
require_context
cd "$ROOT"

mode="${1:?usage: run.sh MODE WORKLOAD OUT [SPEEDUP] [REPEAT]}"; workload="${2:?workload}"; out="${3:?output directory}"
speedup="${4:-1}"; repeat="${5:-1}"; name="$mode-r$repeat"
[ -f "workloads/$workload.yaml" ] || { echo "no workload workloads/$workload.yaml" >&2; exit 2; }
[ "$mode" = round-robin ] || { [ -f "deploy/router/$mode.yaml" ] && [ "$mode" != common ]; } \
  || { echo "no router configuration deploy/router/$mode.yaml" >&2; exit 2; }
[[ "$repeat" =~ ^[1-9][0-9]*$ ]] || { echo "REPEAT must be a whole number from 1, got '$repeat'" >&2; exit 2; }
mkdir -p "$out"

if [ "$mode" = round-robin ]; then
  url="http://sim.$NS.svc:8000"
  description="Kubernetes Service: kube-proxy spreads connections over the pods, blind to load and prompt."
else
  # The chart names the Service after the release (router): router-epp, with the proxy listening on 8081.
  kubectl -n "$NS" get svc router-epp -o jsonpath='{.spec.ports[*].port}' | grep -qw 8081 \
    || { echo "no router-epp Service listening on 8081; is the router installed?" >&2; exit 1; }
  url="http://router-epp.$NS.svc:8081"
  description="llm-d Router ${ROUTER_VERSION}, standalone Envoy + endpoint picker, scoring: $(router_description "$mode")"
fi

scrape=()
while read -r pod ip; do
  scrape+=("--scrape" "$pod=http://$ip:8000/metrics")
done < <(kubectl -n "$NS" get pods -l app=sim -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.podIP}{"\n"}{end}')
[ "${#scrape[@]}" -gt 0 ] || { echo "no model server pods" >&2; exit 1; }

replicas="$(kubectl -n "$NS" get deployment sim -o jsonpath='{.spec.replicas}')"
# Read from the cluster like the replicas: RENDER_CPU is set for deploy-servers.sh, and a run started without it recorded
# the default whatever the render server had been given.
render_cpu="$(kubectl -n "$NS" get deployment render -o jsonpath='{.spec.template.spec.containers[0].resources.requests.cpu}')"
cluster="$(python3 - "$replicas" "$render_cpu" <<'PY'
import json, os, sys, yaml
docs = yaml.safe_load_all(open("deploy/model-servers.yaml"))
cfg = next(yaml.safe_load(d["data"]["config.yaml"]) for d in docs if d and d.get("kind") == "ConfigMap")
cpu = sys.argv[2]                       # Kubernetes gives 1000m back as 1; recorded in millicores, as it is asked for
cpu = cpu if cpu.endswith("m") else f"{round(float(cpu) * 1000)}m"
print(json.dumps({"kind_node_image": os.environ["KIND_NODE_IMAGE"], "router": os.environ["ROUTER_VERSION"],
                  "model_server": {"image": os.environ["SIM_IMAGE"].split("@")[0], "replicas": int(sys.argv[1]),
                                   "tokenizer": os.environ["MODEL"], "render_cpu": cpu,
                                   "config": cfg}}))
PY
)"

job="irb-$mode"
kubectl -n "$NS" delete job "$job" --ignore-not-found --wait=true >/dev/null
kubectl -n "$NS" apply -f - >/dev/null <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: $job
spec:
  backoffLimit: 0
  activeDeadlineSeconds: 3600
  template:
    spec:
      restartPolicy: Never
      securityContext: {runAsNonRoot: true, runAsUser: 10001, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: client
          image: irb-client:dev
          imagePullPolicy: Never
          env:
            - {name: CLUSTER_JSON, value: '$(printf '%s' "$cluster" | sed "s/'/''/g")'}
            # As an environment variable, like the cluster JSON: written into the script, a quote or a $ in it broke
            # the client's shell.
            - {name: DESCRIPTION, value: '$(printf '%s' "$description" | sed "s/'/''/g")'}
          command: ["sh", "-c"]
          args:
            - |
              set -e
              printf '%s' "\$CLUSTER_JSON" > /tmp/cluster.json
              irb trace generate workloads/$workload.yaml -o /tmp/$workload.jsonl
              status=0
              irb run --url $url --model $MODEL --trace /tmp/$workload.jsonl --mode $mode --repeat $repeat --speedup $speedup \
                --description "\$DESCRIPTION" --cluster /tmp/cluster.json $(printf '%q ' "${scrape[@]}") \
                --raw /tmp/raw.jsonl -o /tmp/result.json || status=\$?
              echo "=== irb result"; cat /tmp/result.json
              echo "=== irb raw"; cat /tmp/raw.jsonl
              echo "=== irb end \$status"
          resources:
            requests: {cpu: 500m, memory: 256Mi}
          securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: ["ALL"]}}
EOF

# A client pod that cannot be scheduled (the render server, pods and router already hold the runner's CPU) would sit
# Pending until the workflow's 45-minute timeout and say nothing. Give it two minutes to start, then fail with why.
# Until the Job controller has made the pod, .items[0] is out of bounds and kubectl exits 1; under set -e that ended the
# script at once and without a word (round-robin, which installs no router, gets here soonest). Keep polling.
for _ in $(seq 1 24); do
  phase="$(kubectl -n "$NS" get pods -l job-name="$job" -o jsonpath='{.items[0].status.phase}' 2>/dev/null || true)"
  [ -n "$phase" ] && [ "$phase" != "Pending" ] && break
  sleep 5
done
if [ "${phase:-Pending}" = "Pending" ]; then
  echo "the load client did not start within two minutes:" >&2
  kubectl -n "$NS" describe pods -l job-name="$job" | sed -n '/^Events:/,$p' >&2
  kubectl describe node | sed -n '/^Allocated resources:/,/^Events:/p' >&2
  exit 1
fi

# Wait for the Job to finish, then read its log: attaching to a pod that may already have finished loses output.
for _ in $(seq 1 720); do
  state="$(kubectl -n "$NS" get job "$job" -o jsonpath='{.status.succeeded}{.status.failed}' || true)"   # a blip, not the end
  [ -n "$state" ] && break
  sleep 5
done
log="$out/$name.log"
kubectl -n "$NS" logs "job/$job" > "$log"
grep -q "^=== irb end" "$log" || { echo "the load client did not finish; log in $log" >&2; tail -20 "$log" >&2; exit 1; }
sed -n '/^=== irb result$/,/^=== irb raw$/p' "$log" | sed '1d;$d' > "$out/$name.json"
sed -n '/^=== irb raw$/,/^=== irb end/p' "$log" | sed '1d;$d' > "$out/$name.raw.jsonl"
grep "^irb: " "$log" || true
exit "$(sed -n 's/^=== irb end //p' "$log")"
