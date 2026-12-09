# shared-brain

A local long-term memory layer shared by multiple AI clients — different vendors' CLIs, desktop apps, IDE plugins.

One source of truth. Three layers. Append-only. Auditable.

**English | [中文](README.zh-CN.md)**

[![CI](https://github.com/zminlibra/shared-brain/actions/workflows/ci.yml/badge.svg)](https://github.com/zminlibra/shared-brain/actions/workflows/ci.yml)

---

## Why this exists

If you run more than one AI assistant, you have hit all three of these:

1. **Every assistant starts from zero.** A decision you made in A is invisible to B. A pitfall C stepped on yesterday gets stepped on again today.
2. **Memory accumulates until retrieval stops working.** Once it's tens of thousands of words, you either paste the whole thing into context (expensive, and it dilutes attention) or grep it (rephrase the question and it's gone).
3. **What you wrote into memory can't be traced back.** Two assistants contradict each other and you don't know which sentence to trust.

The idea here is simple: **separate facts from prose, and separate "what to remember" from "how to read it".**

- Facts become structured events in an append-only log. Who wrote it, when, and on what basis — all of it traceable.
- Long documents are chunked semantically into an archive layer, which covers the long-form reasoning that events can't hold.
- Retrieval queries both layers at once and turns a plain-language question into ranked hits.

---

## Architecture

```
                ┌──────────┬──────────┬──────────┐
                │ Client A │ Client B │ Client C │
                └────┬─────┴────┬─────┴────┬─────┘
                     │   MCP stdio (one process per client)
                     ▼          ▼          ▼
              ┌─────────────────────────────────┐
              │        shared_brain_mcp          │  server.py
              └───────────────┬─────────────────┘
                              │
        ┌─────────────────────┼─────────────────────┐
        ▼                     ▼                     ▼
  ┌───────────┐        ┌────────────┐        ┌────────────┐
  │ events.db │        │ archives   │        │ events.jsonl│
  │ FTS5+vec  │        │ doc chunks │        │ audit mirror│
  │ event flow│        │ prose layer│        │ append-only │
  └───────────┘        └────────────┘        └────────────┘
        └──────── dual-path retrieval (RRF + heuristic rerank) ────────┘
```

| Layer | Location | Role |
|---|---|---|
| Audit | `events.jsonl` | Append-only source of truth, greppable by hand, never rewritten |
| Retrieval | `events` table in `shared_brain.db` | FTS5 keyword + vector semantics, RRF fusion, heuristic rerank |
| Prose | `archives` table | Long documents chunked by section (≤350 chars), covering what events can't |

Keeping them apart matters: the event stream stays a *enumerable set of facts* and doesn't get polluted by long-form writing, while the archive layer can be rebuilt incrementally from source files without touching facts.

---

## Quick start

```bash
git clone <repo> && cd shared-brain
pip install -r requirements.txt

# Smoke test: builds a DB in a temp dir, seeds events, builds the archive, runs a query
python tests/smoke.py

# Demo evaluation (50 questions bundled). Bootstraps its own dataset on first run.
python evals/run_eval.py

# With a regression gate — exits non-zero if retrieval quality drops
python evals/run_eval.py --min-hit5 0.75 --min-abstain 0.75
```

No configuration needed for the smoke test. The first run downloads the embedding model (~90 MB).

**Network-restricted environments** (mainland China, corporate proxies): HuggingFace is often unreachable and the download will *hang* rather than fail fast. Either set a mirror or point at a local copy:

```bash
export HF_ENDPOINT=https://hf-mirror.com      # mirror
export SB_EMBED_DIR=/path/to/bge-small-zh-v1.5  # or a pre-downloaded copy
```

### Wiring it into an MCP client

```json
{
  "mcpServers": {
    "shared_brain": {
      "command": "python",
      "args": ["-m", "shared_brain.server"],
      "env": { "SB_DATA_DIR": "/path/to/your/data" }
    }
  }
}
```

---

## Configuration

Everything goes through environment variables. No hardcoded paths anywhere in the code.

| Variable | Default | Meaning |
|---|---|---|
| `SB_DATA_DIR` | `./data` | Data directory |
| `SB_DB` / `SB_JSONL` | under `$SB_DATA_DIR` | Main DB and audit mirror |
| `SB_EMBED_MODEL` | `BAAI/bge-small-zh-v1.5` | Embedding model name |
| `SB_EMBED_DIR` | empty | Local model directory; forces fully offline mode |
| `SB_PARTICIPANTS` | `张三,助手A,助手B,助手C` | Participant signatures, comma-separated |
| `SB_SUPERVISOR` | empty | Supervisor signatures (may write, excluded from participant stats) |
| `SB_ARCHIVE_SOURCES` | example corpus | `label=path;label=path` |
| `SB_USE_IDF` | `0` | IDF-weighted reranking. Faster to converge when query terms usually hit the corpus; off is safer when most query terms are OOV |

---

## Protocol (six rules)

Sharing one memory across multiple clients is not mainly a retrieval problem. It's a governance problem. These six rules were each extracted from a real incident:

1. **Write at the moment of decision.** Append immediately; do not wait for the session to end.
2. **Append only.** No update, no delete. If you got something wrong, append a `correction` and leave the original in place. The only exception is backfilling embeddings — that's a derived index, not a fact.
3. **`author` is an identity key.** Exact signatures only; near-matches are rejected. Two assistants may never sign for each other.
4. **Conflicts are recorded, not adjudicated.** Keep both versions, let the user decide, then append a `decision` to close it out.
5. **Retrieve, don't read through.** Search first. Never dump the whole log into context.
6. **Not found ≠ does not exist.** Every query returns its coverage window. Only when both layers are empty can you conclude absence.

Details in [`docs/protocol.md`](docs/protocol.md).

---

## Retrieval results

51 questions (41 positive, 10 negative), four retrievers on the same set:

| Retriever | hit@1 | hit@5 | MRR | Correct abstention |
|---|---|---|---|---|
| Manual grep | 7.3% | 7.3% | 0.073 | 100% |
| FTS keyword only | 2.4% | 14.6% | 0.079 | 20.0% |
| Vector only | 26.8% | 34.1% | 0.291 | 100% |
| Hybrid (no rerank) | 43.9% | 92.7% | 0.625 | 80.0% |
| **Hybrid (with rerank)** | **56.1%** | **95.1%** | **0.708** | **80.0%** |

Three things worth noting:

- **Manual grep is close to useless on this corpus** (hit@5 of 7.3%). That's the most direct evidence for why a retrieval layer exists at all.
- **Two paths are necessary.** Vector-only (34.1%) and FTS-only (14.6%) each have blind spots; the hybrid reaches 95.1%.
- **Reranking is cheap gain.** Purely heuristic (cosine + query-term coverage + title match), no model, +12.2 points of hit@1, with no drop in abstention.

### The same code on the bundled example corpus (reproducible)

The corpus behind the table above can't be published. So the repo ships 50 questions, 91 synthetic events and 22 archive chunks — run the eval script and you get:

| Retriever | hit@1 | hit@5 | MRR | Correct abstention |
|---|---|---|---|---|
| Manual grep | 0.0% | 2.5% | 0.008 | 100% |
| FTS keyword only | 7.5% | 30.0% | 0.163 | 50.0% |
| Vector only | 20.0% | 37.5% | 0.270 | 100% |
| Hybrid (no rerank) | 57.5% | 77.5% | 0.643 | 80.0% |
| **Hybrid (with rerank)** | **57.5%** | **80.0%** | **0.648** | **80.0%** |

**Where the two tables disagree is itself a finding.** Shared conclusions: grep is useless, dual-path is necessary, hit detection needs a threshold. The difference is reranking — +12.2 points on the real corpus, **+0** on the example corpus.

The reason isn't hard to find: real memory is long-sentence engineering notes queried in casual language, so term overlap is low and "query-term coverage" carries signal. The example corpus is deliberately terse, and the questions are close rewrites of the event text, so overlap is already high and the signal collapses into noise.

That's exactly why the demo is public: **it proves the pipeline is reproducible, and simultaneously proves the gain isn't universal.** Change the corpus style and the weights need re-tuning.

Method, question design and reproduction steps: [`docs/evaluation.md`](docs/evaluation.md).

---

## Limitations (better up front than buried)

- **Out-of-vocabulary questions leak.** For things that simply aren't in the store ("what model is the lab centrifuge"), the retrieval layer gives a false "hit" about 20% of the time. Distinguishing "topically adjacent" from "actually contains the answer" requires a reading layer; retrieval can't do it.
- **Vector search is brute force.** Every query pulls the full matrix and does a dot product. Fine at a thousand events; at tens of thousands you need an ANN index (`sqlite-vec` and friends).
- **No entity graph.** Facts are stored, relations aren't. Multi-hop questions ("the B of A's C") will be weak.
- **Single-node SQLite.** Good for one user with several clients; not for concurrent writes across machines.
- **No memory decay.** All events weigh the same — nothing is weighted by recency or citation frequency.

---

## Full technical report

Design rationale and measurements: [`docs/technical-report.md`](docs/technical-report.md). Covers the trade-offs behind each decision including the alternatives that were rejected, retrieval implementation and where the parameters come from, fourteen post-mortems, and eight open limitations.

## Layout

```
shared_brain/
  config.py    Paths and signatures; the only place env vars are read
  store.py     Event storage: validation, embedding, hybrid retrieval, rerank
  archive.py   Prose layer: chunking, scrubbing, incremental rebuild, search
  server.py    MCP stdio server (eight tools)
  health.py    Deterministic health checks; no model calls
evals/         Evaluation script and question sets
examples/      Synthetic corpus and seed events
docs/          Protocol, evaluation method, technical report (EN + 中文)
tests/         Smoke test
```

## License

MIT
