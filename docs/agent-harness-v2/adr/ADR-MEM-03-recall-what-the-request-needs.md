# ADR-MEM-03: Recall what the request needs, look up the rest, and forget for good

- Builds on: P7.3 governed memory (the run's pin, `remember`, settlement at the run's end), ADR-MEM-01 (settlement
  reads integrity), ADR-MEM-02 (lasting facts said in passing), FIX-R2 C2 (`replaces`).
- Evidence: a five-track literature and product review (loading and recall, writing and consolidation, forgetting
  and controls, safety, evaluation; 2025–2026 sources), summarised under Context.

## Context

The owner asked whether memory follows community practice, loads lazily or on demand, and supports update and
invalidation. Measured against the code:

- **Recall is by recency alone.** Admission lists the actor's accepted, current memories newest first, keeps the
  newest 50 as candidates (`MAX_RECALL_CANDIDATES`), and pins the newest 20 (`MAX_RECALLED_MEMORIES`) whatever the
  request. A person's 21st memory is in no run, however relevant: an old standing preference is crowded out by newer
  trivia, and a fact older than the 50 newest is never even ranked.
- **Nothing is on demand.** The model cannot look a memory up mid-task. `memory_search` exists only in the standalone
  agent library, which harness runs do not use.
- **Correction exists, forgetting does not.** `replaces` retires a memory without erasing it (kept for audit, never
  recalled). The Memories page edits and deletes. In a chat, "forget that" has no tool behind it, and a deleted fact
  is saved again the next time it is said in passing (ADR-MEM-02's pass, or `remember`).
- **A save can go unseen.** The "Saved to your memories" chip reads a completed `remember` call from the message's
  parts; a fact ADR-MEM-02's after-turn pass proposes shows nothing in the chat.

What the review found, and what it changes:

1. **Production assistants pin a small layer and retrieve the rest** (Letta core blocks versus archival search;
   LangMem profile versus collection; ChatGPT reportedly about 33 saved facts plus a recent-chat summary; Anthropic's
   context-engineering guidance: a small up-front file plus just-in-time tools). No vendor publishes an item or token
   budget. A CHI 2026 study found stored memory profiles raised agreement sycophancy by 16–45% on three models, which
   argues against pinning more than the request needs.
2. **Lexical retrieval is a strong baseline.** On MemoryAgentBench (ICLR 2026, independent) BM25 RAG scored 41.5
   overall against 21.1 for Mem0 and 24.0 for Zep; Letta reports 74% on LoCoMo for an agent with only file and grep
   tools. Vendor scores are contested and independent re-runs come in 20–45 points under them; LoCoMo has a reported
   6.4% wrong answer key. So no vendor number justifies an embedding pipeline here, and our own suite has to decide.
3. **Destructive consolidation lost.** Mem0, the reference for LLM-judged ADD/UPDATE/DELETE/NOOP, made add-only its
   default in April 2026, saying the reconcile step was slow and "where context got destroyed". Zep keeps every fact
   with validity times and closes a superseded one rather than deleting it. Our `replaces` already supersedes.
4. **Forget must stay forgotten.** In every major product "forget" stops use; deleting a chat leaves what was learned
   from it; Copilot reportedly re-derives deleted memories when history personalisation is turned back on. The
   lesson: a deletion needs a tombstone the writers respect.
5. **Poisoning is real and only structural controls hold** (SpAIware, the Gemini delayed-trigger write, Claude Code's
   MemoryTrap, MINJA's cross-user poisoning). We already settle writes against the turn's integrity label
   (ADR-MEM-01), send every agent-scope memory to review, keep personal memories out of shared conversations, and
   render memory as quoted data in a user-role message in the uncached tail, never as instructions.
6. **Knowledge updates and abstention are where every system is weakest** (LongMemEval, MemoryAgentBench, BEAM).
   They must be tested on our own cases, not assumed.

## Decision

Four changes, each its own PR, in this order. The first two change what a run is given and what a person sees;
the last two add the model's own lookup and forgetting.

### D1. Recall ranks by the request, with a small standing layer (MEM-03a)

Admission ranks the actor's eligible memories against the run's query (`input.query`) before the label check and
the pin's slice, in Node, over the memory store's own list (no new store, no index, every document store alike):

- **Standing layer:** current `preference` memories, newest first, up to `MAX_STANDING_MEMORIES = 8`. A preference
  ("answer in British English", "keep it short") applies to requests that never mention it, so it is not ranked.
- **Relevant facts:** the rest are scored with BM25 (k1 1.2, b 0.75; Unicode word tokens, case-folded, a short
  stop-word list, possessives folded, Harman's S-stemmer for plurals and nothing more) against the query. Matches come first by score, ties by recency; then the rest by
  recency, so the pin is full and never worse than today's when nothing matches.
- **Candidate pool:** every listed eligible memory (`MAX_MEMORY_LIST`, 200), not the newest 50.
- **Unchanged:** the pin's size (20) and the renderer's bound (4,000 characters) and placement; a person with 20 or
  fewer eligible memories is given exactly the same set as today, only ordered differently. The pin stays fixed for
  the run (journal replay and every attempt see the same text).

**Given only when learned from no source** (2026-12-23). A run is given a memory only when the turn it was learned in
is known to have read nothing; one with sources is found by `recall_memories` (D3). A given memory's sources count for
the answer, so a standing preference learned beside a private file made every later answer, on any subject, readable
only by who can open that file. Looked up, it counts for the answer that used it alone. The rule holds for a person's,
a conversation's and an agent's memories, before the bounds above are filled, and again when the worker fetches the
pin. A correction may name a memory with sources, though no pin holds it. As ADR-MEM-02's pass is not shown those
either, an exact repeat of one takes its place at settlement (`replaces`); a reworded repeat is kept beside it.
A label without sources is not taken at its word: when the journal of the conversation or of a child names anything
read, the question brought a file or a record, or an earlier answer the turn was given used one, the memory says
`unnamedReads` and is only looked up. A journal that cannot be read counts the same. A source picked as a filter only
narrows a search, so it is none. Looked up, a memory that does not say `unnamedReads: false` leaves the list of what
that answer read incomplete, so the answer is shown to the person who asked and to nobody else.

ADR-MEM-02's pass benefits at no cost: its "known" list is the run's recalled set, so a candidate is checked against
the memories most like the message, not the newest 20.

**Pre-registered evidence** (`backend/nodejs/apps/tests/modules/agent-harness/fixtures/memory-recall-golden.json`, deterministic, in CI): at least 40 cases, each a
person's memory set (25–200 entries) and a request with the memories it needs; a case passes when every needed
memory is in the 20 pinned. Ship only if relevance ranking passes at least 95% of cases and recency, measured on
the same file, is reported beside it. Cases include paraphrase that shares no word with the memory (expected
misses, counted, not hidden). Those cases measure the limit of a lexical ranker, not its rate in use, since how many
there are is the suite's choice. D3 is the answer to them: the model can look a memory up in its own words. An
embedding ranker is the next ADR, not a tweak, if real requests show the gap: the `memory.recall_decided` line counts
how many pinned memories the request matched, so the rate in use is measured, not guessed.

### D2. Every save is visible where it happens (MEM-03b)

The chip that says "Saved to your memories · Review" covers proposals from any source in the turn (`remember`,
`code_task`'s `remember` items, the engine's `remember`, ADR-MEM-02's pass), read from what Node recorded for the
turn rather than from tool-call parts. "Saved" and "waiting for your review" are told apart.

### D3. The model can look a memory up (MEM-03c)

A `recall_memories` tool, in the memory toolset next to `remember`, executor-neutral (the loop and every engine
through the Tool Gateway). It searches the actor's own memories with D1's ranker over everything the run could be
given, not only the 20 it was, and returns at most 10, rendered as the same quoted data as recall. The same gates
as recall apply, read at the time of the search: off when memory is off for the org or the person, no personal
memories in a shared conversation, and the label check on every result as the run's person. A deleted memory is
never returned, and a person who can no longer read a source no longer finds what was learned from it.

The worker holds no credential of the person, so the search route (attempt-token, worker only) has Node mint the
short-lived credential it already mints for a schedule's firing and a readmission (`ActorAuthority`, 5 minutes, the
person re-read: not deleted or disabled, the org active) and runs the same `passingTurns` as admission. Rejected: a
list of findable ids fixed at admission in the run's pin (a contract change, and stale for the run's length). The tool's description says when to use it: when the person refers to something they said
before that is not in the given notes.

### D4. Forgetting is governed and stays forgotten (MEM-03d)

- **Tombstones:** deleting a user- or session-scope memory (the Memories page, `forget`, or rejecting a proposal)
  leaves a tombstone: the owner, the scope and a SHA-256 of the memory's normalised key (case, spacing, quotes and
  sentence punctuation set aside, as ADR-MEM-02's duplicate check does), never the text. Kept in their own store
  (Mongo collection, PostgreSQL table), not among memories, so no listing, count or recall can ever show one, and
  erased with the person, the agent and the org as memories are.
- **A tombstone sends a match to review, it never discards it.** A later proposal with the same key, whatever wrote
  it, is not kept at once: it waits on the Memories page like one from a turn that read outside content. A deleted
  fact never quietly comes back from a passing mention (ADR-MEM-02's pass would otherwise re-derive it), and a
  person who later asks to remember it again only has to confirm it. Rejected: discarding the match, which would
  silently lose an explicit "remember this" after a deletion.
- **`forget`:** a `forget(memory_id)` tool for memories the run was given or found with D3, in the person's own
  user or session scope. Like a proposal it settles at the turn's end: in a turn whose label is exactly
  `first_party` the memory is deleted (with its tombstone); in any other turn nothing is deleted and the memory is
  marked for the person to confirm on the Memories page, so outside content in the turn cannot erase what someone
  keeps. Agent-scope memories cannot be forgotten from a chat.

### Not doing, and when to revisit

- **Embeddings for memories:** only if D1's pre-registered paraphrase miss rate is exceeded. It would need all four
  vector stores, erasure across each, and re-embedding when an org changes its embedding model.
- **LLM-judged merging** (ADD/UPDATE/DELETE/NOOP): the reference system abandoned it; `replaces` plus review covers
  corrections without silent rewrites.
- **Decay or TTL:** no controlled evidence it helps; products prune by retention policy, which is an admin control.
- **Admin controls** (retention, purge on disable, audit of memory reads, admin visibility of member memory): EE
  only; OSS keeps today's defaults.
- **Bi-temporal fields:** a superseded memory's validity ends at its correction's `createdAt`; nothing yet queries
  "as of", so no schema change.

## As built

- **D1 (MEM-03a).** `domain/memory-ranking.ts` (`memoryTerms`, `relevanceScores`, `rankForRequest`, pure);
  `recallCandidates` takes the query and ranks every eligible memory before the 50-candidate bound; admission passes
  `input.query` (a regenerated `/review`'s fresh expansion when there is one); `memory.recall_decided` logs `matched`.
  The suite (45 cases, 25–200 memories each, the needed memory always older than the 20 newest): relevance pins
  what 40 of 40 lexical requests need, recency 5 of 40; the 5 paraphrase cases miss under both, as expected. The
  first run passed 38 of 40: a possessive ("Meera's") and a plural ("RFCs") did not meet their memory, so terms fold
  possessives and plurals (Harman's S-stemmer, plain words only, so `Node.js` stays whole). Contract case AD-D1 runs
  the ranking through admission on every store (in-memory, Mongo, PostgreSQL).
- **D2 (MEM-03b).** `MemoryService.savedInTurn` counts the turn's proposals from any of its runs as `saved`,
  `waiting` (for review) and `settling` (not yet settled by the run's ending; discarded ones are deleted, so never
  counted). `GET …/runs/:runId/memories` (chat and agent conversations, in the OpenAPI) answers them to the run's own
  person only, 404 to anyone else. The latest answer reads them (`useTurnMemories`, again every 1.5 s while some are
  settling, at most four reads); once read, the count decides the chip ("Saved to your memories", "Waiting for your
  review", or nothing when all was discarded), and before that, or for an older answer, a completed `remember` step
  still says saved. Older answers make no request, so a long conversation costs one read per turn, not per message.

- **D3 (MEM-03c).** Node: `MemoryService.searchForRun` (shares admission's listing, `eligible`; the unbounded
  `currentRecallable` filter; BM25 over every allowed memory, the label check on the best 20, at most 10 served;
  `memory.search_served` logs counts only), `GET /agent-harness/internal/runs/:runId/memories/search?q=` (attempt
  token, fenced, `q` 1–500 characters; 503 where no actor authority is configured), in the OpenAPI and the QA-26
  inventory. The memory service gets the schedules' actor authority. Worker: `MemorySource.search` (Node and
  in-memory sources, one contract case for both), `RecallMemoriesTool` (`harness_core/memories/recall_tool.py`)
  registered beside `remember` by `recall_memories_tool`. Its own output names no record (`NO_CONTENT_RULE`,
  `tool_kind` `none`); each memory it hands the model notes its label in the run's `SKILL_LABELS_STATE` list, which the
  citation journal records as the call's `skillLabels` and the stamp joins, so what was learned from a record stays
  that record's to see. Where the journal cannot record labels the tool is not offered. A memory's recorded
  integrity is not carried: as for recall (ADR-MEM-01 "Recall treats a reviewed memory as first party"), an
  external memory is only ever accepted by its person's review.

- **D4a (MEM-03d, tombstones).** `domain/memory-tombstones.ts` (`memoryKey`, the same rule as ADR-MEM-02's `_key`, with
  the same cases in both languages; `tombstoneIdOf`, SHA-256 of owner, scope, conversation and key; none for an agent
  memory). The store port gains `bury` (idempotent), `buried` and `unbury`, on the in-memory store, Mongo
  (`agentMemoryTombstones`, index migration `memory-tombstones`) and PostgreSQL (`harness.memory_tombstones`, migration
  `harness_0012`, row-level security as every harness table, the security surface snapshot updated), with two cases in
  the store contract on all three. `deleteOwn` and a rejection bury; accepting on review lifts the tombstone;
  settlement turns an `accepted` into `proposed` for a buried match and logs `buried`. Erasure of the person, the
  conversation and the org takes the tombstones in the same unit.

- **A correction that waits (the held state).** `replaces` retires a memory only while it is still current and
  accepted, in the write that accepts the correction. When another correction replaced it first, or it was deleted or
  sent back to review, the correction is held instead: `proposed`, `settleReason: target_changed`, naming in
  `currentHead` the version it would replace now (null: none is left). Its card quotes that version, and an accept or
  an edit must name it (`expectedCurrentMemoryId`) or answers `MEMORY_CHANGED`. A version sent back to review counts as
  the memory it would itself replace; only when that is gone is it named, and accepting the correction then retires it
  though it was never accepted. Counting it as none was rejected: the correction and that version could both be
  accepted, two current versions of one fact. A reject deletes only what is still unaccepted, checked by the delete.
  An edit lands only while the correction is still held naming the version its card showed, checked by the write; one
  saved while that version is replaced answers the correction held again naming the current one. A lineage longer than
  the lookup follows names the furthest version it read, never none: only a version that is gone is shown as deleted.
  A correction that was itself replaced neither retires nor gives back the memory it replaced.

## Deviations

- **D4's `forget` tool is not built here; ADR-MEM-04 builds it, asked on the approval card instead.** A forget must be the person's decision, and deciding it at the turn's
  end needs either a new store for the request or a journal contract change. The sound design is to have the
  harness's approval card ask the person ("Forget this?") as it does for other destructive tools. That goes through
  the layered approval rules (`harness_core/effects/policy.py`, OWD-7 risk classes), and needs its own design pass.
  Meanwhile a person forgets from the Memories page, and D4a's tombstones keep a deleted fact from coming back.

- D3 lists the tool wherever the run has a memory pin and its journal records labels, even on a deployment with no
  actor authority (the worker cannot know); there the call answers "Memory is unavailable right now; carry on
  without it.".

## Owner amendments

- 2026-11-28: owner asked for deep research with recent trusted sources, assumptions validated and rethought, a
  plan first, then delivery. The review dropped two parts of the first proposal: a vector index (D1 ranks
  lexically, with a pre-registered threshold for revisiting) and LLM-judged merging (abandoned by its reference
  system).

## Status

**Accepted** (2026-11-28). D1–D3 and D4's tombstones are built (one PR after ADR-MEM-02, #6776, merges); D4's `forget` tool is ADR-MEM-04's (`forget_memory`, asked on the approval card).
