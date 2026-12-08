# Evaluation method

Retrieval systems are easy to fool yourself about. It feels fine, then someone rephrases the question and it's gone — and you have no way to prove which.

This evaluation exists for three reasons only: **reproducible, comparable, falsifiable.**

**English | [中文](evaluation.zh-CN.md)**

---

## 1. Why not use an LLM as judge

Having a model read the results and decide whether the answer was found looks convenient, and costs you three things:

- Scoring isn't reproducible — two runs on the same set can disagree.
- The judge's preferences quietly favour your implementation.
- When metrics are bad, you can't tell whether retrieval is weak or the judge is.

So this harness uses only **something with an objective answer**: the gold provenance. Every question is annotated with the event id or document section that holds the correct information. If it appears in the result set, that's a hit; if not, it isn't. Scoring is deterministic.

## 2. How questions are designed

Four types, each probing a different capability:

| Type | What it measures | Example |
|---|---|---|
| `fact` | Can a precise fact be retrieved | "How many chunks does the archive have" |
| `semantic` | Does it still recognise a rephrasing | "Do writes survive an embedding failure" |
| `crosslayer` | Can history that only exists in the prose layer be found | "Does the free tier support external scripting" |
| `negative` | Does it dare say "not present" | "What model is the lab centrifuge" |

**Two construction rules:**

- Gold must be verified against the source text — never reverse-engineered from retrieval output. Deriving gold from results is letting the system under test write its own exam.
- Negatives must be *topically adjacent but factually absent*, not unrelated trivia. Strip out the hard cases and you're left with free points; the metric stops meaning anything.
- Spread questions across time periods and topics. Picking only the sections you know well inflates the score.

## 3. Four baselines

Same question set, same scorer, four retrievers:

1. **grep** — the manual approach: substring search over the store. This is the floor.
2. **FTS only** — keyword path only.
3. **Vector only** — semantic path only.
4. **Hybrid** — keyword + vector fused with RRF, optionally reranked.

The point of the comparison isn't which wins. It's **proving each path earns its keep**. If the hybrid isn't better than every single path, the added complexity is pure cost.

## 4. Reading the metrics

- `hit@1` — share of questions where the correct answer ranks first. Users usually read only the first result, so this matters most.
- `hit@5` — share where it's in the top five. Measures whether the candidate pool is deep enough.
- `MRR` — mean reciprocal rank of the correct answer. Coarse ordering quality.
- **Correct abstention** — share of negative questions where the system says "no strong match" when the store genuinely lacks the fact.

**High hit@5 with low hit@1 means retrieved but ranked wrong** — that calls for reranking, not more recall.
**Low hit@5 means the candidate pool is too shallow** — only then is recall expansion the right move.

That distinction matters a lot. Doing it the other way round (adding recall first) amplifies noise, and abstention gets worse.

## 5. Reproducing

```bash
python evals/run_eval.py                                  # bundled example corpus
SB_EVALSET=/path/to/your.jsonl python evals/run_eval.py   # your own questions
```

Results print to the terminal and are written to `evals/eval_report.md`, including per-question detail and the list of failures.

## 6. Two measured findings

**PRF is a negative result.** Pseudo-relevance feedback — taking the top 3 from a first pass, extracting terms, and expanding the query — produced zero gain on positives here, while correct abstention fell from 83% to 50%. The mechanism is straightforward: it pulls the query vector toward the corpus, so unrelated queries also start to look related. Lesson: **once recall is sufficient, adding more recall only amplifies false positives.**

**Reranking is cheap gain, but not universal.** Purely heuristic, no model involved — `0.55 × cosine + 0.30 × query-term coverage + 0.15 × title match` over a 3× candidate pool — lifted hit@1 by 12.2 points with no drop in abstention. On the bundled example corpus the same code gains 0. Title weight is higher than coverage for a reason: a title is a hand-distilled short phrase, so matching it carries more information than matching a word buried in body text.

## 7. A note on sample size

Sample size determines how much you can trust any of this. At 22 questions, reranking measured +18.2 points. Expanded to 51 questions, it settled at +12.2 — small-sample inflation being shaved off is exactly the part that was illusory.

**Running this evaluation, the first thing it shaves off is your own confidence.** That is the point.
