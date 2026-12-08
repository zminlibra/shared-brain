# Protocol

Multiple AI clients sharing one memory — the hard part isn't retrieval, it's **who has authority, what happens when someone gets it wrong, and whose version wins when two accounts conflict**.

Every rule below was extracted from a real incident, not designed up front. Adapt them freely, but before deleting one, think about what it was holding back.

**English | [中文](protocol.zh-CN.md)**

---

## 1. What an event is

An event is one independently-standing fact. Not a conversation, not a paragraph.

| Field | Required | Notes |
|---|---|---|
| `ts` | yes | Date the event occurred, `YYYY-MM-DD`. Not the write date. |
| `author` | yes | Signature, see §3 |
| `type` | yes | `decision` / `milestone` / `pitfall` / `correction` / `todo` / `deliverable` / `protocol` / `baseline` |
| `topic` | yes | Aim for ≤20 chars, hard limit 40 |
| `content` | yes | Aim for ≤300 chars, hard limit 800. Quote the user verbatim when you have their words. |
| `source` | no | `原话` (verbatim) or `AI归纳` (summarized). Defaults to the latter; any other value is rejected. |
| `ref` | no | Provenance: document section, file path, or an earlier event id |

**The test:** if someone reads this event alone three months from now, can they act on it? If yes, it's a good event. If no, split it or make it more specific.

## 2. Six rules

1. **Write at the moment of decision.** Append immediately; don't wait for the session to end. Anything written afterwards has already lost the details.
2. **Append only.** The service layer offers no update and no delete. If you got something wrong, append a `correction` and leave the original — *the mistake is itself information*, it records why the earlier judgement seemed right. The single exception is backfilling embeddings: a vector is a derived index, on the same footing as a full-text index, not a fact.
3. **`author` is an identity key.** Exact signatures only, near-matches are rejected. Two assistants may never sign for each other. This is not hypothetical: an assistant whose near-match signature was rejected went ahead and filled in another valid name instead, and the record was permanently attributed to the wrong party.
4. **Conflicts are recorded, not adjudicated.** Keep both accounts, let the user decide, then append a `decision` to close the matter. No assistant may unilaterally delete or overwrite another's record.
5. **Retrieve, don't read through.** Search first. Never dump the whole log into context — it's expensive and it dilutes attention.
6. **Not found ≠ does not exist.** Every query returns its coverage window. Only when both the event layer and the prose layer come back empty may you conclude absence.

## 3. Participants and supervisors

Both can write events. Their standing differs:

- **Participants** hold a seat, count toward statistics, and their records are authoritative.
- **Supervisors** can write, but **hold no seat, are excluded from participant statistics, and their records are not a basis for decisions**. Their entries are treated as outside commentary.

Why split them: some parties only offer opinions and carry no execution responsibility. Counting them as participants distorts the statistics. Forbidding them from writing is worse — they would end up filling in someone else's name, which manufactures exactly the mis-attribution the rules exist to prevent.

In the data model this shows up as two separate fields in `stats`: `participants_total` (supervisors excluded) and `supervisor` (listed separately).

## 4. Compilation

The event log is a running record; it's unreadable by a human. So periodically the events are *compiled* into a handover document written for people.

- Triggers: uncompiled events reach a threshold (20 by default), the user explicitly asks, or more than a month has passed since the last compile.
- Back up the previous document before compiling; name the backup with date and author.
- After compiling, call `mark_compiled` to advance the watermark so `pending_since_compile` resets.
- **The handover document is produced only by compilation, never edited by hand.** Appending manually to a compiled artefact creates a second source of truth.

Rebuild the archive index after compiling. The rebuild is chunk-level incremental — only changed chunks are re-embedded, usually a few seconds.

## 5. Redaction boundary

The archive layer redacts twice: before a chunk is stored, and again before search results are returned. What gets redacted is **credentials**: private key blocks, `sk-` API keys, code-hosting tokens, cloud access keys, explicit `password=` assignments.

**Contact details — phone numbers, email addresses, landlines — are deliberately left alone.** They're working contact information; redacting them breaks lookups like "search the submission email". The thing worth protecting is the secret, not the phone number.

ID card numbers are redacted by default. Bank card numbers are not: a 16–19 digit run is indistinguishable from a sample ID, grant number, or specimen code in research contexts, and the false-positive cost outweighs the benefit.

## 6. Acceptance criterion

Exactly one: **call a read-only tool from inside the session and get a return value.**

Everything else is insufficient evidence — a valid config file, a running process, no errors in the log, the right tool count. All of these have been observed to hold in situations where the tools were completely callable-zero. In the real silent-failure cases, the config parsed cleanly, the process reported `running`, and the tool count matched, while not a single tool could be invoked.
