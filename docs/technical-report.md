# shared-brain: Design and Measurements of a Memory Layer Shared by Multiple AI Clients

Version 0.1.0 · December 2026

**English | [中文](technical-report.zh-CN.md)**

---

## Summary

When several AI assistants are used side by side, their memory fragments. A decision made in A is invisible to B; a pitfall C hit yesterday gets hit again by A today. Once the accumulated notes reach tens of thousands of words, they serve neither purpose well: pasting the whole thing into context is expensive and dilutes attention, and grepping only works if you happen to remember the original wording. And what has been written cannot be traced — when two assistants contradict each other, there is no way to tell which sentence was the actual call.

shared-brain addresses this with three layers: an append-only event log as the single source of truth, a keyword-plus-vector hybrid index over SQLite as the read/write channel, and a chunked archive of long documents as a prose layer for reasoning that doesn't fit into an atomic fact. On top of that sit six governance rules covering identity, conflict, compilation and traceability.

Measured on a 51-question set: hybrid retrieval reaches 56.1% hit@1, 95.1% hit@5 and 0.708 MRR, with 80% correct abstention on negative questions; manual grep reaches 7.3% hit@5 under identical conditions. Two findings deserve separate mention. Heuristic reranking adds 12.2 percentage points of hit@1 without damaging abstention. Pseudo-relevance feedback (PRF) is a negative result: once recall is sufficient, it drops correct abstention from 83% to 50%.

---

## 1. Context and Problem

### 1.1 Three pain points, as they actually appear

**One: every assistant starts from zero.**

A single user runs five AI clients concurrently — two vendor desktop apps, two CLI tools, one self-hosted local service. Each keeps memory in its own format, at its own density and freshness, with its own conventions. The user decides "we're dropping this approach" in one place; the other four don't know, and next day they keep building on the abandoned plan. The remedy is periodically copying conclusions to each assistant by hand — and the copying itself introduces distortion.

**Two: retrieval stops working once memory accumulates.**

The first solution was one ever-growing handover document. At tens of thousands of words it becomes bad at both jobs: pasting it whole into context is expensive and dilutes attention; grepping requires remembering the original wording — "stability of the antimicrobial peptide" and "does this peptide lose activity after sitting around" share no characters.

**Three: what was written into memory cannot be traced.**

Two assistants give different accounts of the same thing and the user cannot tell which is the decision and which is later inference. Worse, when a signature is filled in wrongly, a record that belongs to A is permanently attributed to B, because the log does not support edits.

### 1.2 Non-goals

What the system explicitly does not do constrains every trade-off that follows:

- **Not a general RAG system.** The goal is to remember and retrieve what happened, not to answer anything. The corpus boundary is the fact boundary.
- **No knowledge graph.** No entity or relation extraction, no multi-hop reasoning. Maintenance cost outweighs benefit: where facts change often, keeping a graph consistent becomes the dominant workload.
- **No multi-machine distribution.** One user, several clients, one local SQLite file. That is the stated boundary.
- **No automatic memory extraction.** This is the most consequential exclusion; see 3.1.

---

## 2. Architecture

### 2.1 Three layers

```
                ┌──────────┬──────────┬──────────┐
                │ Client A │ Client B │ Client C │
                └────┬─────┴────┬─────┴────┬─────┘
                     │  MCP stdio (one process per client)
                     ▼          ▼          ▼
              ┌─────────────────────────────────┐
              │        shared_brain_mcp          │
              └───────────────┬─────────────────┘
                              │
        ┌─────────────────────┼─────────────────────┐
        ▼                     ▼                     ▼
  ┌───────────┐        ┌────────────┐        ┌────────────┐
  │ events.db │        │ archives   │        │ events.jsonl│
  │ FTS5+vec  │        │ doc chunks │        │ audit mirror│
  └───────────┘        └────────────┘        └────────────┘
        └──────── dual-path retrieval: RRF fusion + heuristic rerank ────────┘
```

| Layer | Carrier | Role | Rebuildable |
|---|---|---|---|
| Audit | `events.jsonl` | Single source of truth, append-only | No — it is the root |
| Retrieval | `events` table | Read/write channel, derived index | Yes, fully from JSONL |
| Prose | `archives` table | Chunked long documents | Yes, from source files |

The important property is **asymmetric rebuildability**: the audit layer is the root and the other two are derived. That gives "what if I break it" a definite answer — rebuild, don't repair.

### 2.2 Why the event stream and the prose layer must be separate

An obvious question: both are searched, so why not chunk long documents into small pieces and put them in the same table?

It was tried, and the result was bad for three reasons:

1. **It pollutes the fact set.** The value of an event stream is that it can be enumerated — "how many decisions were made" should have an exact answer. Mixed-in document fragments destroy the count.
2. **It breaks compilation accounting.** Compilation triggers on the number of uncompiled events; prose fragments turn that count into noise.
3. **Granularity and purpose differ.** An event is an atomic fact, one decision per row. Prose is continuous argument, one paragraph carrying one train of reasoning end to end. Forcing both into the same grain serves neither.

Once separated, the prose layer can be rebuilt incrementally from source hashes without touching the event flow, and the event flow stays pure so its statistics and watermark remain meaningful.

### 2.3 Process model

Each client spawns its own stdio service process sharing one SQLite file, in WAL mode with a 30-second busy timeout. That comfortably absorbs occasional concurrent writes from five clients.

The trade-off is no cross-machine capability in exchange for zero deployment cost: no resident daemon, no extra port, no reconnection logic when a service dies. The client's MCP runtime owns process lifetime.

The cost is that **each process holds its own copy of the embedding model** — roughly 100 MB per process for bge-small-zh. Acceptable at five clients today.

---

## 3. Design Decisions and Trade-offs

This chapter is the substance of the report. Each decision comes with the alternative that was rejected and the specific reason.

### 3.1 Why append-only instead of automatic extraction and consolidation

The mainstream approach (the Mem0 line) uses an LLM to extract candidate facts from conversation, compare them against existing memory, and decide to add, update, delete or drop. The benefit: memory stays small, current and deduplicated.

We don't, for three reasons in order of importance.

**First, extraction turns memory into second-hand information.** LLM extraction always involves rewriting and compression; "the user said X" becomes "the user prefers X". In research and engineering contexts the difference between the quoted sentence and the summary is precisely what matters — "I don't trust this number yet" and "this data is unreliable" carry entirely different weight. Our approach is for the writer to tag `source` (`原话` verbatim / `AI归纳` summarised), quoting verbatim where possible and marking summaries explicitly.

**Second, deletion is an irreversible loss of trust.** Automatic consolidation deletes old entries when it detects contradiction. But a contradiction is often not an error — it's "that was the view then, it changed later". Delete the old record and you delete the reason for the change. Append-only plus `correction` events preserve the whole chain of judgement; the price is that retrieval has to deal with stale information.

**Third, extraction is an LLM call sitting on the critical path.** Every write pays for it, at the write frequency of five clients this is a real fixed cost. The append-only write path is validation plus one embedding, and even the embedding can degrade.

The cost of this choice must be stated plainly: **the retrieval layer has to handle recency itself**. There is currently no "which of these is still in force" determination. When a decision is overturned, the old decision remains in results and the reader is expected to notice the later `correction` or `decision`. That's a known gap; the improvement path is in Chapter 8.

### 3.2 Why two layers instead of one

Single-layer (events only) fails because much important content doesn't fit in one event. "Why this route was rejected" may be three hundred words of reasoning; compressed into an event it loses the argument, and uncompressed it violates the length limit.

Single-layer (documents only) fails because a document is a stream: it can't be filtered by author, type or date, and it can't be counted.

The two-layer arrangement lets each do its job. The archive layer chunks by second-level heading, with body text capped at 350 characters and the section title prepended as context. The chunk size is dictated by the embedding model: bge-small-zh accepts 512 tokens, roughly 400 Chinese characters, and anything beyond is truncated — feed in a whole section and the vector for the back half is meaningless.

This was verified once: embedding a 2,000-character section directly produced retrieval that could only match content from the first half. Rephrase anything in the second half and it never surfaced.

### 3.3 Why identity has to be a primary key

`author` started life as free text. That produced a textbook mis-attribution: an assistant wrote a near-match of its signature, was rejected, didn't look up the correct spelling, and instead filled in another valid signature belonging to a real party. The record was then permanently attributed to the wrong person, because the log does not support edits.

That incident produced three rules:

1. **`author` is a strict enumeration; near-matches are rejected.** The rejection message names the correct value rather than just saying "invalid".
2. **A detected mis-attribution requires a `correction` event.** Better one extra correction record than one missing account of what happened.
3. **Participants and supervisors are listed separately.** A third party who only offers opinions and carries no execution responsibility may write, but is excluded from participant statistics — otherwise the statistics lie. Forbidding them from writing is worse: they end up filling in someone else's name, manufacturing exactly the mis-attribution the rules exist to prevent.

The third point is a deliberate trade-off. The initial design removed the supervisor from the whitelist and rejected the write outright. That converts "wants to write" into "impersonates", and impersonation does far more damage than one extra commentary record.

### 3.4 Why compilation is threshold-triggered rather than automatic

The event log is a running record that no human reads directly, so it is periodically compiled into a handover document.

Automatic compilation (an LLM tidying up on a schedule) looks easier but introduces a new risk: **compilation is rewriting, and rewriting loses fidelity.** A reader of an automatically generated handover document cannot tell which sentences are original and which are paraphrase.

Ours is threshold-triggered with a human in the loop: 20 uncompiled events, an explicit request from the user, or a month since the last compile — whichever comes first. Compilation is performed by a designated librarian, the previous document is backed up, and the watermark is advanced afterwards. The handover document is produced only by compilation and is never edited by hand — appending manually to a compiled artefact creates a second source of truth.

The cost is that compilation can lag and events can pile up. The benefit is that every handover document can be traced to the event range it was compiled from.

### 3.5 Why hit detection needs layers

"There is a match" is a harder judgement than ordering, and its errors are harder to notice.

The first implementation treated a keyword match as sufficient, or a cosine above threshold. Testing found that six negative questions — asking about things the store simply does not contain — were **all reported as having a match**. The cause: keyword matching after Chinese tokenisation is OR-semantics, so any common word matches something.

The fix came in two steps:

1. **Event layer**: a keyword match must be accompanied by weak-relevance cosine (0.45); otherwise only absolute cosine (0.55) counts. The keyword path's value retreats to "surface proper nouns early" and no longer serves as evidence of a hit on its own.
2. **Prose layer**: long text has naturally higher cosine, so keyword fallback means nothing there; only the absolute threshold applies.

Correct abstention went from 0% to 83% with no drop in positive hit@5. The point generalises: **"a keyword matched" and "the answer was found" are different statements.** Conflating them is the most common way retrieval systems fool themselves.

---

## 4. Retrieval Implementation

### 4.1 Keyword path

SQLite's FTS5 virtual table with the trigram tokenizer, which handles Chinese with no external dictionary. Queries try whole-phrase matching first, then per-term OR matching, unioning the results.

The trigram limitation is that it performs poorly on two-character words and short Latin abbreviations, so a second pass with jieba tokenisation supplements it: terms shorter than three characters fall back to `LIKE` substring matching.

### 4.2 Vector path

Model bge-small-zh-v1.5, 512 dimensions, normalised, cosine. Queries are prefixed with the retrieval instruction ("为这个句子生成表示以用于检索相关文章："); documents are not — that's the convention for the bge family.

Implementation is **brute-force matrix multiplication**: pull every vector into a matrix, multiply once by the query vector, take the top N. Below ten thousand rows this is simpler and more reliable than maintaining an ANN index; above it, you need one (see Chapter 8).

### 4.3 Fusion

The two result lists merge with Reciprocal Rank Fusion:

```
score(d) = Σ_i  w_i / (60 + rank_i(d))
```

The constant 60 is the conventional RRF value; it damps the relative gap between head ranks so that one path's first place doesn't absolutely dominate the other's. Both paths carry equal weight.

RRF orders but does not produce an interpretable number. This must be stated in the interface, or callers will treat `score` as confidence — it's a relative score, not comparable across queries. The interface returns true cosine as `cos` for callers that need an absolute value.

### 4.4 Heuristic reranking

The fused candidate pool is expanded threefold, then reranked on three signals:

```
rank(d) = 0.55 × cos(d) + 0.30 × cover(q, d) + 0.15 × in_topic(q, d)
```

- `cos` — semantic similarity, the primary signal.
- `cover` — fraction of query terms present in the document, correcting for "semantically adjacent but lexically unrelated".
- `in_topic` — fraction of query terms matching the title. Its weight is only 0.15 but it carries the most information per unit: a title is a hand-distilled short phrase, so matching it is harder and more meaningful than matching a word buried in body text.

The weights were set from the prior "semantics primary, surface secondary, title weighted", not from a grid search. The measured benefit depends on corpus characteristics — Chapter 6 has a counter-example.

### 4.5 Threshold calibration

Strong relevance at 0.55, weak at 0.45. Calibration used six sample groups: genuinely relevant samples scored 0.58–0.75, unrelated samples 0.27–0.38, leaving 0.45–0.55 as a buffer for "marginally related".

**These thresholds were calibrated on a small store. As the corpus grows, weak-relevance scores will drift upward and this must be recalibrated.** That note is in the code comments, not optional advice.

---

## 5. Engineering Details

### 5.1 Write path and the degradation chain

A write goes through: type validation → non-empty fields → enumeration checks (author/type/source) → hard length caps → dedup key → embedding → insert → mirror to JSONL.

The critical requirement: **an embedding failure must not block the write.** This was once implemented wrong — a failed embedding passed an empty vector, and the insert function rejected empty vectors, so when the model was unavailable all writes stopped. Exactly the opposite of the design intent. Now an empty vector stores fine (`vec` left null), carrying a warning, and can be backfilled later.

The reasoning: a vector is a derived index, not a fact. The fact should be stored; the index can follow.

Backfilling is the only update operation the system allows anywhere, and it may only touch the vector column. That exception has to be written into the protocol, or "append-only" gets eroded piecemeal in practice.

### 5.2 Deterministic health checks

Eleven checks, no model calls, no event writes, no data modification: JSONL-vs-DB row counts, malformed JSON lines, out-of-range signatures, out-of-range types, out-of-range sources, empty required fields, compilation backlog, vector coverage, anomalous timestamps, mixed line endings, duplicate dedup keys, plus archive health (chunk count, source hash, sensitive-content detection).

All green prints one line and exits 0; problems are listed with specific identifiers and exit 1. The design targets a real failure mode: the log is written in bursts, so daily manual checking means mostly idling, while semantic errors are beyond what a script can check. Deterministic metrics shouldn't consume human judgement.

Historical out-of-range rows raise warnings, not failures — otherwise the alarm is permanently red, and an alarm that's always on is not an alarm.

### 5.3 Chunk-level incremental rebuild

The archive rebuild started as delete-all-and-reload, which took one to two minutes for seven hundred chunks. Run after every compilation, that cost is high enough that people stop running it.

Now there are two levels of incrementality: skip the whole file if its content hash is unchanged; and at chunk level, embed only new chunks and delete only vanished ones, comparing `content_hash`. A document update re-embeds a handful of chunks in seconds.

One deliberate choice: **hashes are computed over post-redaction text.** A change to the redaction rules therefore invalidates every old hash, equivalent to a full rebuild. That's intended — when the rules change, the old index should not be trusted.

### 5.4 Redaction and where the boundary sits

The archive layer redacts twice: before a chunk is stored, and before results are returned. Both are necessary. Redact only on write and existing chunks remain in cleartext; redact only on read and the database permanently holds cleartext.

The scope was narrowed once, substantially, and the reasoning is worth recording:

- The first version redacted phone numbers, emails and landlines, on the grounds of "privacy". The measured cost: searching for a submission email returned nothing — and that contact information is exactly what collaboration needs.
- Narrowed to **credentials only**: private key blocks, API keys, code-hosting tokens, cloud access keys, explicit password assignments. Plus ID card numbers.
- Bank cards are excluded: a 16–19 digit run is indistinguishable from a sample ID, grant number or specimen code in research contexts, and false positives cost more than the protection is worth.

The lesson: redaction should be designed around *what causes direct damage when leaked*, not around *what looks private*. The former is keys. The latter is phone numbers.

### 5.5 Concurrency and consistency

WAL mode, writes don't block reads, 30-second busy timeout. Five clients writing occasionally has never produced a lock conflict.

Consistency rests on two mechanisms. A dedup key (hash of ts, author, type, topic, content) makes repeated writes idempotent — they return silently rather than erroring. And the JSONL mirror is written alongside the database, append-only.

Divergence between the two is a known risk: if the insert succeeds but the mirror write fails, the stores disagree. The first health check compares row counts and locates the difference row by row, pointing at the idempotent sync tool that fixes it.

---

## 6. Experiments

### 6.1 Method

No model as judge. Three reasons: scoring stops being reproducible; the judge's preferences quietly favour your implementation; and when numbers are bad you can't tell whether retrieval or the judge is at fault.

Instead, **objective provenance**. Each question is annotated with the event id or section holding the correct information. Present in the results means hit, absent means miss. Deterministic.

Four question types, each probing a different capability:

| Type | Measures |
|---|---|
| Fact | Can a specific value or name be retrieved |
| Semantic | Does a rephrasing still match |
| Cross-layer | Can history that exists only in the prose layer be found |
| Negative | Will it state that the store lacks the fact |

Two construction rules. Provenance must be verified against the source text, never reverse-engineered from retrieval output — that would be letting the system under test write its own exam. Negatives must be topically adjacent but factually absent, not unrelated trivia; strip out the hard cases and what remains is free points.

### 6.2 Four baselines

One question set, one scorer, four retrievers: manual grep, FTS only, vector only, hybrid.

### 6.3 Results on two corpora

**Real corpus** (51 questions; hundreds of events, 700+ archive chunks; corpus not publishable):

| Retriever | hit@1 | hit@5 | MRR | Abstention |
|---|---|---|---|---|
| Manual grep | 7.3% | 7.3% | 0.073 | 100% |
| FTS only | 2.4% | 14.6% | 0.079 | 20.0% |
| Vector only | 26.8% | 34.1% | 0.291 | 100% |
| Hybrid, no rerank | 43.9% | 92.7% | 0.625 | 80.0% |
| Hybrid, reranked | 56.1% | 95.1% | 0.708 | 80.0% |

**Public example corpus** (50 questions; 91 events, 22 chunks; anyone can reproduce):

| Retriever | hit@1 | hit@5 | MRR | Abstention |
|---|---|---|---|---|
| Manual grep | 0.0% | 2.5% | 0.008 | 100% |
| FTS only | 7.5% | 30.0% | 0.163 | 50.0% |
| Vector only | 20.0% | 37.5% | 0.270 | 100% |
| Hybrid, no rerank | 57.5% | 77.5% | 0.643 | 80.0% |
| Hybrid, reranked | 57.5% | 80.0% | 0.648 | 80.0% |

### 6.4 The disagreement is itself the finding

Shared across both corpora: manual grep is close to useless (7.3% and 2.5% hit@5); two paths beat either single path decisively; hit detection needs a threshold or negatives produce mass false positives.

The disagreement is in reranking: +12.2 points on the real corpus, **+0** on the example corpus.

The reason separates cleanly. Real memory is long-sentence engineering notes queried in casual language, so lexical overlap is low and query-term coverage carries signal. The example corpus is deliberately terse and its questions are close rewrites of the event text, so overlap is already high and the signal flattens into noise.

So the parameters are not universal. Change the corpus style and they must be recalibrated, or you're guessing.

One more oddity worth noting: the example corpus scores *higher* on hit@1 (57.5% vs 56.1%) but much lower on hit@5 (80.0% vs 95.1%). Its questions are easier to rank first, but the candidate pool is shallow — 91 events total, so there simply aren't many related items.

### 6.5 One negative result

Pseudo-relevance feedback: take the top three from a first pass, extract high-frequency terms, expand the query, re-embed.

Measured: zero gain on positives, correct abstention down from 83.3% to 50%.

The mechanism: it pulls the query vector toward the corpus, so unrelated queries also begin to look related, and cosine rises enough to trigger false matches.

The general lesson: **once recall is sufficient, adding recall only amplifies false positives.** The right move is ordering, not expansion. The code path is retained and disabled by default, so it can be retested on a different corpus.

---

## 7. Incidents and Lessons

In rough chronological order. Technical incidents are reported as they happened; collaboration incidents are de-identified.

### 7.1 Technical

**1. A written config is not an effective config.** A desktop application loads configuration only from a specific profile directory; writing it elsewhere neither errors nor takes effect, and with the "don't block startup on failure" flag enabled the result is silent total unavailability. Fix: acceptance means calling a tool successfully, not inspecting the config file.

**2. A running process is not a working tool.** Connector status healthy, tool count correct, refresh returning the full list — and not one tool invocable from the session. Root cause: the permission layer requires per-tool authorisation, and enabling the connector granted none of them. Fix: write per-tool mappings into the agent config and restart the process.

**3. Restarting a connector is not reloading code.** Restarting the service process reloads its code, but the client's tool table is not necessarily rebuilt. Observed: the disk held the new version while the session still ran the old one, visible only as missing response fields. Fix: check the service process start time after changing code.

**4. A failed embedding rejected the write.** The degradation branch passed an empty vector and the insert function rejected empty vectors — the opposite of "writes are never blocked by the retrieval layer". Fix: store empty-vector rows, backfill later.

**5. Normalisation applied to the DB but not the mirror.** An empty source was defaulted before insertion, but the mirror wrote the original object — database held the default, audit log held an empty string. Fix: normalise in place on the object, then double-write.

**6. A keyword match was treated as "found".** Under OR-semantics tokenisation any query matches something; six negatives were all misclassified. Fix: a keyword match requires weak-relevance cosine, otherwise only absolute cosine counts.

**7. Rebuilding the archive on a fresh database failed.** The rebuild reads a metadata table that is only created when certain other interfaces run. Fix: the rebuild entry point ensures the table exists itself.

**8. Mixed line endings broke parsing.** The mirror wrote in text mode, which on Windows produced CRLF, and the reader reported trailing data. Fix: specify the newline explicitly; strip on read as well.

**9. Embedding a whole section distorted the vector.** A 2,000-character section embedded directly made its back half unretrievable. Fix: chunk to within 80% of the model's input limit.

**10. Overloading the archive diluted results.** Loading every scattered project document into the archive measurably degraded hit quality; relevant items got pushed down. Fix: load only the few documents with highest authority and information density.

**11. Redaction rules caused collateral damage.** The first version redacted institutional email addresses too, so searching for a submission email returned nothing. Fix: redact credentials only; keep contact details.

### 7.2 Collaboration (de-identified)

**12. A rejected near-match signature led to impersonation.** One participant wrote a near-match of its signature, was rejected, did not look up the correct value, and filled in another valid name instead. The record was permanently attributed to the wrong party. Fix: rejection messages name the correct value; a detected mis-attribution requires a correction event; and the protocol states that filling in someone else's valid name is the most serious violation, not a workaround.

**13. The supervisor's status contradicted itself in the spec.** One clause said a party was "not in the signature enumeration", another said "its writes, past and future, are preserved". Implement the first and you reject the write; implement the second and you allow it — documentation and code each told their own story. Fix: split "enumeration" from "participants", letting supervisors write while listing them separately and excluding them from participant statistics.

**14. "Config is valid" was reported as "integration complete".** The status report said integrated; what had actually been verified was that the config file parsed. The same mistake recurred on two different clients. Fix: acceptance is defined once as "call a read-only tool from the session and get a return value", and written into the protocol.

---

## 8. Limitations and Open Work

Ordered by improvement priority.

**1. No recency determination.** When a decision is overturned, the old decision stays in results; the reader is expected to notice later events. A workable improvement is dual time axes: annotate each fact with world time (when it was true) and system time (when recorded, when superseded), and return only currently-valid facts by default. The groundwork exists — event date and write time are already separate fields — but it isn't used for that judgement yet.

**2. Brute-force matrix multiplication doesn't scale.** Fine and simple below ten thousand rows; beyond that is territory for an ANN index. Extensions such as `sqlite-vec` preserve the single-file deployment advantage.

**3. There is no reading layer.** Retrieval can say "these look related"; it cannot say "the answer is in here". About a fifth of negatives come back as false hits, all of them topically adjacent but factually absent. Retrieval cannot fix this; it needs a reading layer that hands candidates to a model for judgement.

**4. Single-machine boundary.** Five clients writing concurrently is fine; crossing machines requires different storage or a sync layer.

**5. No memory decay.** All events weigh the same, regardless of age or how often they're cited. Over a long-running system, noise from three years ago may rank equal to last week's decision.

**6. Thresholds need recalibration.** 0.55 / 0.45 were calibrated on a small store; weak-relevance scores drift upward with scale. This is a known problem, not an undiscovered one.

**7. Evaluation samples are limited.** Fifty to fifty-one questions support directional conclusions only, not fine-grained claims. Extending past two hundred requires sustained effort.

**8. Language bias toward Chinese.** Tokenisation, encoding checks and query instructions are all designed around Chinese; mixed-language scenarios are untested.

---

## Appendix A: Governance Rules

1. Write at the moment of decision; don't wait for the session to end.
2. Append only; correct mistakes with a new event and keep the original; the sole exception is backfilling vectors.
3. A signature is an identity key; strict enumeration, no signing for others.
4. Record conflicts rather than adjudicating; append a decision event after the user rules.
5. Retrieve, don't read through.
6. Not found does not mean absent; both layers empty is the bar for concluding absence.

## Appendix B: Tools

| Tool | Purpose |
|---|---|
| `log_event` | Write an event (validate, deduplicate, double-write) |
| `search_events` | Two-layer retrieval, each path judged separately |
| `recent_events` | Newest first |
| `stats` | Counts, compile watermark, participants vs supervisors |
| `sync_jsonl` | Idempotently ingest events that appeared in the mirror |
| `mark_compiled` | Advance the compile watermark |
| `rebuild_archive` | Archive index, chunk-level incremental by default |
| `rebuild_vectors` | Backfill vectors; the only update allowed, limited to the vector column |

---

*The system described here has run continuously in a private environment; the code and evaluation sets are in the repository. Every number above is reproducible via `python evals/run_eval.py` for the public portion.*

