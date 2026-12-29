# What each scorer gives a pod

The endpoint picker multiplies each scorer's score for a pod by the scorer's weight, adds them up, and the max-score
picker sends the request to the pod with the highest total (pods that tie are taken in turn). So whether a load
scorer can pull a request away from the pod that already holds its prompt's prefix comes down to one comparison: how
far apart can the load scorer put two pods, against how far apart the prefix scorer puts them.

Everything below is read from the llm-d Router source at the pinned commit
[`b9393d1`](https://github.com/llm-d/llm-d-router/tree/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92) (v1.0.0).

| Scorer | Reads | Score for a pod | Widest gap between two pods | Modes |
|---|---|---|---|---|
| [`prefix-cache-scorer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/scheduling/scorer/prefix/plugin.go#L135-L187) | The router's own record of which prompt blocks it sent to which pod | Share of this prompt's blocks the pod holds | 1; about 0.98 for a RAG prompt whose document one pod has seen | every `prefix-*`, `precise-*`, `router-default` |
| [`load-aware-scorer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/scheduling/scorer/loadaware/load_aware.go#L100-L116) | Waiting queue, scraped | 0.5 when empty, else 0.5 × (1 − waiting / threshold), threshold 128 | 0.5 | `load-aware`, `prefix-load-*` |
| [`queue-scorer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/scheduling/scorer/queuedepth/queue.go#L88-L117) | Waiting queue, scraped | (longest − its own) / (longest − shortest); 1 for every pod when the queues are equal | 1, but 0 while no pod has a longer queue than another | `prefix-queue`, `precise-queue`, `router-default` |
| [`running-requests-size-scorer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/scheduling/scorer/runningrequests/runningrequest.go#L88-L117) | Requests running, scraped | The same rescaling, of running counts | 1 | `prefix-running` |
| [`active-request-scorer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/scheduling/scorer/activerequest/active_request.go#L170-L203) | Requests the router sent to the pod and has not seen finish: its own count, not scraped | 1 when idle, else (busiest − its own) / busiest | 1 | `prefix-active*`, `precise-active*` |
| [`kv-cache-utilization-scorer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/scheduling/scorer/kvcacheutilization/kvcache_utilization.go#L86-L96) | KV-cache usage, scraped; the simulator reports the blocks running requests hold over all blocks | 1 − usage | The difference in usage | `router-default` |

"Scraped" means read from the pods' `/metrics`, by default every
[50 ms](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/server/options.go#L53),
so requests that arrive between two scrapes are all scored on the same numbers. The active-request count changes as
the router sends each request.

## Where the prefix score comes from

`prefix-cache-scorer` scores a pod by the share of the prompt's blocks it holds, but it does not look in the pods'
caches itself; a *producer* hands it that picture per pod, and the router ships two.

- **Approximate** (every `prefix-*` mode, `router-default`): the
  [`approx-prefix-cache-producer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/requestcontrol/dataproducer/approximateprefix/plugin.go)
  the scorer spawns by default. After each routing decision it records that the chosen pod now holds this prompt's
  block hashes, in an LRU of its own, and scores later prompts against that record. It is a memory of where the
  router sent things: it does not know when a pod evicted a block, and it never sees requests that reached a pod
  another way.
- **Precise** (the `precise-*` modes): the
  [`precise-prefix-cache-producer`](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/requestcontrol/dataproducer/preciseprefixcache/producer.go#L343-L433)
  reads what the pods say they hold. Each simulated pod publishes its cache's block-stored and block-removed events
  over ZMQ on port 5557, as vLLM does, on the topic
  [`kv@<ip>:<port>@<model>`](https://github.com/llm-d/llm-d-inference-sim/blob/v1.0.0/pkg/kvcache/block_cache.go#L477); the producer learns the pods from the picker's
  endpoint notifications, [opens one subscriber per pod](https://github.com/llm-d/llm-d-router/blob/b9393d1a9f1d5a72ecd86f8d2b643ab54c2a9b92/pkg/epp/framework/plugins/requestcontrol/dataproducer/preciseprefixcache/extractor.go#L66-L72),
  and keeps an index of block hash → pods. Each event carries the blocks' token ids, so the producer re-hashes
  them with its own block size and seed and nothing has to match the pods' hashing. A prompt is tokenized on the
  pods' render server by the `token-producer`, hashed in the same 16-token blocks, and looked up; the score is the
  matched share per pod, keyed by `<address>:<port>` to line up with the topic.

The precise picture costs a tokenizer call per request and a subscription per pod; what it buys is the question the
`precise-*` runs answer. The two can differ in either direction: the approximate record overstates a pod that has
since evicted the blocks, and understates the pod that holds a prefix the router did not know about (here, nothing
reaches the pods around the router, so that case does not arise).

## What the ranges predict

Written before the runs of the last four modes, so the results can prove it wrong.

- At equal weights, a load scorer takes a request away from the pod holding its prefix only when the gap it puts
  between that pod and another is larger than the prefix gap. For a RAG prompt that is close to 1.
- `load-aware` can never do it (at most 0.5), which is what the `prefix-load-2x` and `prefix-load-q8` runs showed.
- The three rescaled scorers can, but only at the extreme: the pod holding the prefix has to be the busiest and the
  other the least busy, because only then is their gap the full 1. They should move some traffic off the busiest pod,
  not spread it evenly.
- `queue-scorer` only acts while some pod has requests waiting. At the load in this trace queues are short, so of the
  three it should change the least.
- `router-default` weights the prefix 3 and each load signal 2, so a full prefix match (about 3) can only be beaten
  when the busy pod is the busiest by both queue and KV-cache usage. Expect it to behave much like `prefix-aware`.

## What happened

Eight runs of each in [one CI run](https://github.com/sunilmehta-si/k8s-inference-routing-benchmark/actions/runs/40650965766)
([results](../results/scorers/README.md)). Two predictions held, two did not.

- **Held: `load-aware` cannot undo the pile-up.** Its balance was again far above prefix-load-aware's (0.95 against
  0.61), and prefix-load-aware again sent most requests to a few pods.
- **Wrong: the rescaled scorers would move only some traffic.** `prefix-running` (balance 0.98) and `prefix-active`
  (0.95) spread the work as evenly as `load-aware`. The prediction got the mechanism right and the frequency wrong:
  a rescaled scorer acts when the pod holding the prefix is the busiest, and a pile-up makes it the busiest, so the
  extreme case is every case that matters. Each request that lands on the busiest pod makes the next one less likely
  to.
- **Held: `queue-scorer` changes the least.** Balance 0.66, close to prefix-load-aware's and below load-aware's in
  every run. Queues rarely differ at this load.
- **Partly wrong: `router-default` would behave like `prefix-aware`.** It kept prefix routing's cache hits (83%, the
  most of any router here) and much of its pile-up (0.68), as predicted, but it beat prefix-load-aware on median,
  p95 and p99 in every run and had the best p95 of all six. A likely reason, not measured here: the weight-3 prefix
  match decides when one pod clearly holds the prompt, and the two load signals at weight 2 decide between pods whose
  matches are close, a case the prediction did not consider.

## The real cache picture

The `precise-*` runs ([results](../results/precise/README.md)) swap the approximate producer for the precise one in
`prefix-aware`, `prefix-active` and `prefix-queue`. Every precise router found two to three more points of cache hits
than its counterpart in all eight runs: the estimate does not see evictions and keeps sending a document to the pod a
burst first landed on, while the index follows the blocks. With a load scorer beside it the hits became a better tail
(p99 60 to 150 ms lower, goodput and the RAG p95 better in every run). The cost sits at the median: the `token-producer`
calls the render server for every prompt before the lookup, and `prefix-active` kept the better TTFT p50 in all eight
runs (71 against 84 ms). The load balance did not change in any pair that held: the prefix score decides which pod a
prompt points at, and the load scorer pulls as before.

Speculative indexing ([results](../results/precise-spec/README.md)) credits the chosen pod with a prompt's blocks at
once, for two seconds, instead of waiting for its event. It was better than plain `precise-active` on median, p95, hits
and the RAG p95 in seven of eight runs and even on p99: the gap the event leaves is real but small at this request
rate. The median still trails `prefix-active` in every run (78 against 72 ms), so the remaining cost is the tokenizer
round trip, which no indexing setting removes.

At prefix weight 2 ([results](../results/precise-p2/README.md)) the hits gain vanishes: `prefix-active-p2` and
`precise-active-p2` sit within half a point, the approximate router ahead in seven of eight runs. With the prefix score
worth twice the load score, a pod that holds a document outscores an idle one whichever producer says so, and the
estimate's stale entries change nothing; the index's advantage is in catching the prompts a strong load scorer would
otherwise move to a pod that does not hold them. The tail still improved in every run (p99 658 to 615 ms, goodput 99.7
to 100%), the median still paid the tokenizer round trip.

On eight pods ([results](../results/precise-eight-pods/README.md)) the same shape holds at weight 1 (tail and hits to
the index in every run, median to the estimate in seven). At weight 2 the estimate's pile-up comes back (balance 0.52,
against 0.60 in the eight-pod dataset) and the index spreads it (0.68) while the estimate keeps slightly more hits: a
block the estimate still credits to a pod that evicted it keeps pulling prompts there, which is where the pile-up comes
from, and the index stops crediting it. Speculative indexing hurt on eight pods: crediting the chosen pod before its
event arrives is a self-fulfilling pile-up when a burst has more pods to spread over, and hits and balance both fell in
every run.

Two more runs place the cost. Doubling the render server's CPU ([results](../results/render-cpu/README.md)) left the
median gap at 11 ms against 13, so the round trip is the extra network hop and request handling, not tokenizer CPU.
On the control trace ([results](../results/precise-control/README.md)) the medians were level: a 400-to-1,500-word
prompt prefills for hundreds of milliseconds and a 10 ms hop before it disappears. The precise router's p99 and
goodput were still better in every run there, with 3 to 4% cache hits for both routers, which says that when nothing
matches the two producers do not score alike: the approximate one still reports tiny matches from its record and nudges
prompts toward a pod, the precise one reports none and leaves the choice to the in-flight count.

Under load ([3x on four pods](../results/speedup-3/README.md), [4x](../results/speedup-4/README.md),
[3x on eight pods](../results/eight-pods-speedup-3/README.md)) the scorers' gaps change shape. Queueing grows the
load scorers' signal: the rescaled scorers pull harder as the busiest pod gets busier, which is why every active
router beats the Service by more at a higher rate. The tokenizer round trip stays a fixed 10 ms while medians rise,
so the precise index's median cost stops holding at 3x on four pods and the gaps among routers stop holding at 4x,
when every pod has a queue whatever the router does. With eight pods the rate is absorbed and the weight-2 picture
sharpens: the prefix score dominates the in-flight count, hits and tail go up, spread goes down, and the real cache
picture on that router recovers some spread (0.71 against 0.64) and the best p99 of any router.

## Weights around prefix-active

[Eight runs each](../results/active-weights/README.md) of `prefix-active` with the prefix at weight 2, then the
in-flight count at weight 2. The prefix at 2 kept the most cache hits of any router (83%) with the best p95 and p99,
at balance 0.85; the count at 2 spread the work most evenly and was slower at every percentile. The in-flight count
already spans 0 to 1, so doubling it only lets an evenly loaded pod outvote a cached one more often, and a cache miss
costs more than a short wait. Doubling the prefix instead lets the count act only when a pod is far busier than the
rest, which is the pile-up case.

In [the same run](../results/head-to-head/README.md), `prefix-active-p2` and `router-default` were not reliably
different on latency or hits: both keep about 83% of the prompts' blocks cached. They differ in what breaks a
near-tie. The chart's default adds two scraped signals at weight 2 each, so its tie-breaks see the pods as they were
at the last scrape; `prefix-active-p2` adds the router's own count, which changes with every request it sends, and
spread the work better in seven runs of eight.

## Eight pods

[The same trace on eight pods](../results/eight-pods/README.md) made the mechanism plainer. A prefix scorer's choice
does not depend on how many pods there are: the pod holding the document wins, so doubling the pool doubled the
idle share and the prefix routers' balance fell to 0.29, 0.36 and 0.60. A rescaled load scorer's choice does depend
on the pool: the busiest pod scores 0 against seven others at 1, so `prefix-active` stayed at 0.93. The queue-based
load-aware scorer lost its edge over round-robin because eight pods' queues are rarely long enough to differ.
