# Methodology

## What is measured

| Metric | Where it comes from | Why |
|---|---|---|
| Time to first token (TTFT) p50 / p95 / p99 | The client: from sending the request to the first streamed content token | What a user waits for; prefill and queueing both land here |
| End-to-end latency p95, time per output token | The client | Decode speed, which a router can only harm by overloading a pod |
| Goodput | The client: share of all requests (failures included) whose TTFT met the objective, 1 s by default | One number that a router cannot improve by dropping slow requests |
| Prefix-cache hit rate | The pods: `vllm:prefix_cache_hits_total / vllm:prefix_cache_queries_total`, after minus before | The mechanism, counted by the servers rather than inferred from latency |
| Load balance | The pods: `vllm:request_success_total` per pod; 1.0 is even, 1/n is one pod doing everything | What prefix affinity costs |
| Client lateness p95 | The client: how much later than scheduled it sent requests | A run over 250 ms is flagged: the client, not the router, was the bottleneck |

Percentiles are nearest-rank over the requests that got an answer; failures are counted separately.

## The workload

[`workloads/chat-rag-mix.yaml`](../workloads/chat-rag-mix.yaml): five minutes, three tenants, 1,672 requests
(about 5.6 a second), prompts of 400 to 2,600 words.

- **support**: a 400-word system prompt; chat sessions of 2 to 8 turns 15 s apart on average, each turn resending
  the conversation; and RAG questions over 16 help-centre articles of 900 to 1,600 words, popular ones asked most
  (Zipf, s = 1.1).
- **legal**: a 600-word system prompt and RAG questions over 24 contracts of 1,200 to 2,000 words.
- **batch**: one-off prompts of 400 to 1,500 words that share nothing; no router can help them, so they show what
  each router costs traffic it cannot accelerate.

Prompt text comes from a fixed vocabulary of common English words that the Qwen and Llama tokenizers encode as one
token each, so words are close to tokens. Arrivals are Poisson. The cluster workflow replays the trace at 2x
(`SPEEDUP`), about 11 requests a second, so the pods run at a load where routing decisions show.

### The control: one-off-heavy

[`workloads/one-off-heavy.yaml`](../workloads/one-off-heavy.yaml): the same five minutes and about the same rate
(1,472 requests), but 94% of them one-off batch prompts and the rest one small support assistant's chat turns. Only
3% of its prompt words were sent before, against 86% in chat-rag-mix. A router that scores prefixes has almost
nothing to find, so this trace shows what prefix scoring costs when it cannot help, and whether the load scorers'
gains on chat-rag-mix came from the cache or from the spread.

[Its results](../results/one-off-heavy/README.md): the routers that pair the prefix scorer with a rescaled load
scorer still beat round-robin and load-aware on median and p95 in every run with hits at 3 to 4%, so that part of
their advantage is the load scoring: 6 to 7% off round-robin's median, against about a third on chat-rag-mix, and
22 to 32% off its p99. Prefix scoring alone was less evenly loaded than round-robin in every run and no slower.

### Shared prefix, exactly

Each prompt is a chain of segments: system prompt, document, then messages in order. A request's
`shared_prefix_words` is the length of the longest leading chain of whole segments that an earlier request in the
trace already sent. A chat turn shares everything up to its previous question, but not the previous answer: the
trace's history is written by the generator, not by the simulator, so that answer is new text to the server. Across
the trace this is 86% of all prompt words: the ceiling for any router's prefix-cache hit rate, before evictions.

The trace is replayed at twice its recorded rate unless a dataset says otherwise (`speedup-3` replays at three times,
and a result records the speedup from 0.6.0 on). Results from different speedups are not comparable and `irb report`
refuses them side by side once both record it.

## The model servers

Four replicas of the [llm-d vLLM simulator](https://github.com/llm-d/llm-d-inference-sim), configured in
[`deploy/model-servers.yaml`](../deploy/model-servers.yaml). The committed datasets all ran simulator v1.0.0; a run
today uses the release pinned in [`deploy/versions.env`](../deploy/versions.env), and `irb report` refuses to put the
two side by side.

- Latency: the simulator's "8B-class model on H100, balanced load" reference profile with the per-token calculator.
  Prefill is 30 ms plus 0.25 ms per prompt token not found in the prefix cache; decode is 12 ms per output token;
  both slow to 2x as a pod reaches its concurrency limit of 8.
- Prefix cache: real token blocks. A vLLM render server tokenizes each prompt with the Qwen2.5 tokenizer and the
  simulator hashes 16-token blocks the way vLLM does. Each pod holds 2,048 blocks (32,768 tokens).
- The cache is small next to a real H100's on purpose. The hot set here (system prompts, the popular documents,
  live sessions) is about twice one pod's cache and fits in all four together, the regime where routing decides the
  hit rate. A larger cache relative to the traffic would make every router look the same; a smaller one, none.

The render server that tokenizes for the pods is also where the `precise-*` routers tokenize every prompt before
routing it, so its CPU request is part of what they cost. It is 500m in every committed dataset but `render-cpu`, which
asks for 1000m; the cluster workflow's `render_cpu` input changes it, and a result records the value under `cluster.model_server.render_cpu`, so runs with
different values are refused side by side like any other server difference.

### Pool size

Four pods is the default: enough for a prefix router to concentrate work on a few and for the spread to show, few
enough that every router's run fits a CI runner's four CPUs beside the render server and the router. The cluster
workflow's `replicas` input runs the same trace on another pool size; the eight-pod dataset uses it. A result's
`cluster.model_server.replicas` records the size, report titles name it, and the dataset tests check it, so runs on
different pool sizes are never compared as if they were the same cluster.

## The routers

`round-robin` is a ClusterIP Service. The others are the [llm-d Router](https://github.com/llm-d/llm-d-router)
v1.0.0 in standalone mode: Envoy in the endpoint picker's pod, asking it over ext_proc where each request should go.
The sixteen configurations in [`deploy/router/`](../deploy/router/) differ only in their scorers, weights and parameters
([what each scorer reads and scores](scorers.md)):

- `load-aware`: `load-aware-scorer`, from the pods' waiting queues (it does not read running counts).
- `prefix-aware`: `prefix-cache-scorer` in its default estimate mode: the picker remembers which pod it sent each
  prompt's blocks to and prefers the pod with the longest match. It does not read the pods' caches.
- `prefix-load-aware`: both, weight 1.0 each, the router's own estimated-prefix sample configuration.
- `prefix-load-2x`: both, with the load scorer at weight 2.0. The equal-weight configuration sent most requests to
  two pods in every run; this asks whether favouring load keeps the cache hits and spreads the work.
- `prefix-load-q8`: both at weight 1.0, with the load scorer's queue threshold at 8 instead of 128. The scorer gives
  `0.5 × (1 − waiting / threshold)`, so with 128 a few waiting requests barely register; 8 is the pods' concurrency.
- `prefix-queue`, `prefix-running`, `prefix-active`: `prefix-load-aware` with `load-aware-scorer` swapped for
  `queue-scorer`, `running-requests-size-scorer` or `active-request-scorer`. Those three rescale their signal across
  the pods being compared, so the least loaded pod scores 1 and the most loaded 0, twice the gap `load-aware` can
  make. `prefix-active` counts the router's own requests in flight rather than scraped metrics.
- `prefix-active-p2`, `prefix-active-a2`: `prefix-active` with the prefix, then the in-flight count, at weight 2.0.
  `prefix-active` gave up four points of cache hits against `prefix-load-aware`; these ask what each weight buys.
- `precise-aware`, `precise-active`, `precise-queue`: `prefix-aware`, `prefix-active` and `prefix-queue` with the
  picker's estimate replaced by the pods' real cache contents. Each pod publishes its KV-cache block events, the
  picker subscribes to every pod and indexes them, and prompts are tokenized on the pods' render server and looked up
  ([how the two producers differ](scorers.md#where-the-prefix-score-comes-from)). Same scorers and weights as the
  counterpart, so each pair measures what a true cache picture is worth.
- `precise-active-p2`: `prefix-active-p2`, the best approximate router, with the precise producer and nothing else changed.
- `precise-active-spec`: `precise-active` with the producer's speculative indexing: the chosen pod is credited with a
  prompt's blocks at once, for two seconds, instead of when its block-stored event arrives, so the second request of
  a burst finds the first one's pod before it has finished prefilling.
- `router-default`: the scoring the router chart installs by default (`queue-scorer` 2, `kv-cache-utilization-scorer`
  2, `prefix-cache-scorer` 3), on the same filter and picker as the rest. The CI chart job fails if the chart's
  default at the pinned commit stops matching it.

Shared settings ([`common.yaml`](../deploy/router/common.yaml)): the simulated pods as the `InferencePool`, fail
closed both in the pool and in Envoy, and resource requests a CI runner can hold (the chart's defaults ask for 12
CPUs; a runner has 4).

## Fairness rules

- Every router runs on its own fresh kind cluster with newly created model servers: no warm caches carried over.
- Every router replays the same trace, checked by sha256 when results are compared.
- Results record the model servers' image and full configuration; comparing different ones is refused.
- The load client runs inside the cluster, not through a port-forward, and records its own lateness.

## Repeats

One run on a shared CI runner is an anecdote: the first two cluster runs of this project agreed on what prefix
scoring does to the cache and disagreed on what it does to median latency. So every router runs several times
(three by default, the `repeats` input of the [cluster workflow](../.github/workflows/cluster.yml)), each time on
its own fresh cluster. A workflow run starts all its jobs within minutes of each other, in no fixed order, so the
runs of one workflow run share a time window. Runs with the same repeat number always come from the same workflow
run, and `irb compare` pairs them.

`irb report` shows each router's median with the range across its runs, and picks the best value by median. The
README states a difference between two routers only when it held in every repeat; a difference that changes sign
between repeats is reported as no difference, however large one run made it look.

A difference between two routers counts only when both ran in the same CI run. Runs on different days share the
trace and the pins but not the runners, and the scorer comparison and the weight comparison each said their best
router had "the most cache hits of any router", by about half a point, from different runs. Put in the same run,
the two were not reliably different ([head-to-head](../results/head-to-head/README.md)). A superlative across
datasets is a lead to test in one run, not a result.

A dataset's eight repeats normally come from one dispatch. The chat-rag-mix dataset came from four runs within an hour
(repeats 1, 2, 3 to 5 and 6 to 8), and the precise dataset from two dispatches of the same commit minutes apart
(repeats 1 to 3, then 4 to 8). Their tests record that, and every other check (same trace, same servers, same tool
version, no errors, the client kept up) applies across all of a dataset's runs.

## Limits

- **A simulator is not a GPU.** It reproduces the timing model and the cache, not kernel effects such as batching
  efficiency changing with prompt mix. Conclusions are about routing decisions, not absolute latency.
- **Two traces, two pool sizes.** Ratios of working set to cache, prompt lengths and load all move the result;
  the workload spec makes each of them a parameter.
- **CI runners are noisy neighbours.** Runs share a 4-CPU machine with the Kubernetes control plane. The pods'
  counters are exact, but what they count moves with timing: a router that weighs live load chooses differently
  when a pod is momentarily slow, so hit rate and balance vary between runs too, if less than the latency tails.
  Hence the repeats.
- **Estimated prefix scoring in the `prefix-*` routers.** The picker guesses where blocks live from its own routing
  history. The `precise-*` routers read the pods' KV-cache events instead, and each pair measures what the guess costs.
