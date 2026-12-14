# ADR-MEM-06: The record is the memory: evidence first, a hierarchy rendered by code, and three honest answers

- Builds on: ADR-MEM-01 (settlement reads integrity), ADR-MEM-02 (lasting facts said in passing), ADR-MEM-03 (recall
  by the request, lookup, tombstones), ADR-MEM-04 (forget asks the person), ADR-MEM-05 (measured, bounded, stored
  once, re-checked).
- Amends: ADR-MEM-01 and ADR-MEM-02 (one rule, E4); ADR-MEM-05 D7, D10 and D11, its serving rule and its "no new
  model call" consequence.
- Supersedes: ADR-MEM-05 D8 and D12, and three entries of its "Not doing" list (search over past conversations,
  bi-temporal data, a memory graph). The full table is under "What happens to ADR-MEM-05".
- Evidence: the public memory benchmarks and the papers that analyse them, the code on main, and three rounds of
  independent design review with probes. Sources are listed at the end, each checked against its primary page.
  Work not peer reviewed is marked as a preprint. Every external figure is as its source reports it; none was
  re-run by us.

## Status

**Proposed** (2026-12-13), amended 2026-12-14 with seven further decisions, E16 to E22 (see "Amendments of
2026-12-14"). Nothing here is built. Every expected score in this ADR is an estimate, not a result.

## Context

ADR-MEM-01 to ADR-MEM-04 are built and ADR-MEM-05 is proposed. Together they give a person a small set of **kept
memories**: short governed facts the model proposed and the person can see, edit and delete. Kept memory answers
"what should the agent always know about me". It does not answer "what did I say in March", "how many times did
I", or "what is true now, and what was true then". Those questions are what the public benchmarks ask, and what
people ask an assistant that has been used for a year.

### What the benchmarks say

Memory loses an answer at one of three stages, and each has its own evidence.

- **Write loss: the answer was dropped when history was turned into memories.**
  - A fact-extraction memory system scored 49.00% on LongMemEval's 500 questions against 82.40% for a long-context
    model given the history (preprint, arXiv 2603.04814, table 3).
  - A plain retrieval baseline over raw history ranked first in six of seven benchmark and model settings, ahead
    of the strongest compared memory system by 0.13 to 5.53 points (Raw-RAG, preprint, arXiv 2610.30755).
  - In a controlled comparison with six memory systems, the strongest raw-history retrieval baseline led on both
    benchmarks; oracle retrieval showed that some systems lose the answer when they build memory and others keep
    it and fail to retrieve it (preprint, arXiv 2610.24671).
- **Access loss: stored, but not served.**
  - With a strong reader, exact search alone scored 87.1, vector search alone 83.6 and both together 94.8, on a
    116-question subset (Chronos, preprint, arXiv 2603.16862, table 3; no interval is given).
  - In the best documented LongMemEval-S run, 11 of the 21 misses of the first pass are multi-session questions
    (Archivist, preprint, arXiv 2609.38021, per-type table). The paper does not say how many of them lacked
    evidence in the packet, so this ADR does not claim a cause; E15's error attribution measures it for our runs.
  - PipesHub's recall today is lexical and scores 0 of 5 on the paraphrase cases of its own golden suite.
- **Use loss: served, and read wrongly.**
  - Even with perfect retrieval, a weak reading strategy costs up to 10 points (LongMemEval, for GPT-4o).
  - Whether a model uses memory it was given is a separate question from whether it was retrieved ("Delivered, Not
    Used", preprint, arXiv 2611.01718).
  - Counting fails only at high load. On agent trajectories (AMA-Bench) a retrieval-style memory and one that
    computes aggregates are level at 1 to 15 matching steps (72.9 against 71.2); above 100 they score 2.7 and 48.6
    (TallyMem, preprint, arXiv 2610.19474, table 10). The highest bucket has 37 questions, and none of it is
    dialogue.

Other findings this design leans on:

- On MemoryAgentBench's conflict questions, the benchmark's own rule, "the newest statement about a fact wins",
  answers 80.25%. For 67 of the rest the answer can be reached only through a statement that was overwritten;
  they are a third of the multi-hop questions at the 262K size (preprint, arXiv 2610.09193). So nothing is
  overwritten.
- Adding extracted facts to index keys raised recall@k by 9.4% and answer accuracy by 5.4% on average, and
  time-aware query expansion raised recall on temporal questions by 6.8% to 11.3% when a strong model expands the
  query (LongMemEval, sections 5.3 and 5.4).
- An entity graph beat a flat index 0.892 to 0.760 with a stronger extractor and 0.620 to 0.614 with a weaker
  one, at 1,181 against 156 minutes of extraction, and did worse than flat in the paper's other value setting
  ("Does Memory Need Graphs?", preprint, arXiv 2601.01280). So no graph is built from model-extracted triples.
- An event index mattered little to a strong reader and much to a weaker one: removing it cost 2.6 points with
  the stronger model and 34.5 with the weaker (Chronos, table 3).
- At ten million tokens, the BEAM ablation gives −8.5% without retrieval and −8.3% without noise filtering, its
  two largest effects (arXiv 2510.27246).

The best documented LongMemEval-S results are 95.60% (Chronos; 478 of 500) and two passes of 479 and 475 of 500
(Archivist, reported as 477 ± 2; its abstract says the differences "establish neither superiority nor
equivalence"). The prior is therefore against structure: a design must first match plain retrieval over raw
history, and each layer above it must show what it buys.

### What an enterprise needs that no benchmark tests

Every public memory benchmark is one person talking to one assistant. None tests the things a company deployment
must get right:

- **Permissions.** An answer written by a run that read a record is only as visible as that record, checked when
  it is served, not when it was written.
- **Revocation.** When a reader loses access to a source, memory derived from it stops being served from the next
  check, on every path.
- **Erasure.** A deleted conversation is gone from every place memory copied it to, including an answer in another
  conversation that restated it.
- **Isolation.** Two people in one org, using one agent, never see each other's memory through any hook, tool,
  export or file.
- **Injection.** Text from the web, a connector or a tool, once it is in a conversation, must not come back later
  as an instruction in a fresh one.
- **Honesty about outages.** "An outage is not an absence" ([AGENTS.md](../../../AGENTS.md)): memory that could
  not be checked must not be reported as "nothing found".
- **Audit.** What a run did with memory can be reconstructed afterwards, without the audit trail becoming a second
  copy of the content.
- **Pluggable stores.** All of it holds on both document stores, four vector stores and three graph stores.

### What review found in the first drafts of this design

The first draft extended kept memory upwards: claims extracted from whole turns, model-written summaries above
them, labels joined per turn. Three review rounds, each with probes, found defects of one family: memory reading
its own output, and guarantees resting on an event arriving. The decisions below are the root-cause fixes, most of
them made by removing something.

1. **Labels snowball.** A turn's label joins everything its model saw, including served memory. If that label
   feeds memory, labels grow each time memory is served. A review model put the median label at over 1,500 sources
   and most rounds unservable after 2% record churn, against a median of 4 today (invented rates; only the
   direction is relied on).
2. **Memory reads itself.** Three failures from one cause: a deleted fact returned through an answer that restated
   it; an event was counted once per time it was recalled; an old value became current because the assistant
   mentioned it.
3. **Conversations are not immutable.** Answers are regenerated, messages removed, conversations forked, shared and
   deleted. Anything keyed by message id alone breaks on the first regenerate or fork.
4. **The after-turn step cannot carry a ledger.** It runs at most once, under a short time limit, before the run's
   terminal commit (`MemoryExtractionStep`, a `PostRunStep`). A crash loses its work.
5. **Ordered replay into indexes fails.** A slow embedding call could write an entry after its erasure had been
   recorded as complete.
6. **A mark is not a control.** Injecting outside text "marked as untrusted" still injects it.
7. **Stored summaries carried most of the risk and the weakest evidence.** Erasing one fact from model-written
   prose, and intersecting the permissions of everything a summary drew on, had no sound answer.
8. **Withheld counts are an oracle.** "3 results hidden" tells the reader that something exists.
9. **Memory as record nodes leaks.** Many listing, counting and reindex methods read the `records` collections and
   never pass a memory gate.
10. **The headline gate had no power.** Rejecting "at most 95.8%" on 350 held-out questions needs 342 correct; at a
    true 97.0% that happens 28% of the time.
11. **A gate that reads memory's own rows lags.** Between a delete and the job that processes it, memory's rows
    still describe the deleted conversation.
12. **`remember` could launder a card.** A model holding a memory card from another conversation could propose its
    content as the person's statement.
13. **The audit trail was a second copy.** A journal that stores served text keeps it after erasure; a journal that
    stores ranks 1, 2 and 5 says two candidates were dropped.
14. **Today's wiring would not carry it.** Settlement after a run is fire-and-forget (`MemoryService.settleQuietly`,
    with a sweep as backstop); the memory pin is computed inside three admission stores (`memoryPin`); a failed
    policy read means "off" on one path and "always review" on another; Node and Python normalise memory text
    differently (`memoryKey` against `_key` in `memory_extraction.py`); and the Mongo harness conversation writer
    writes the conversation models directly, past the conversation repository.

## Terms

- **Part.** One version of one message part: `user` (the person's text) or `answer` (the assistant's text).
- **Holder.** What a derived item hangs from: a part's content key, or the root id of a kept memory's correction
  chain. Never a claim id and never a version.
- **Claim.** One typed, dated statement taken from a `user` part, with the exact span that supports it.
- **Kept memory.** The governed memory rows of ADR-MEM-01 to ADR-MEM-05. Unchanged by this ADR except where the
  table below says so.
- **Authority.** The document store (MongoDB or PostgreSQL). **Projection:** an index or graph entry derived from
  it.
- **Card.** One memory item as shown to the model: id, kind, both dates, who said it, the text and its quote.

## Decision

Fifteen decisions. Like ADR-MEM-05, this ADR records decisions and the invariants each must keep; store queries,
field names, page sizes and prompt wording are settled in the build PRs, whose tests pin every invariant they
touch. A build PR that cannot keep an invariant comes back here as an amendment.

The design in four sentences: **the record is the memory. Memory reads only what the person wrote; it never reads
its own output. Everything above the raw text is computed by code from dated claims. An answer names its evidence
or says which of three things happened: found, nothing there, or could not check.**

Memory stays inside the agent harness, behind the org's Labs flag, as ADR-MEM-05 decided.

### E1. Raw conversation parts are the evidence, addressed by version

Decision: the base layer of memory is the person's own conversation history, searched as it was written. Each
message is addressed as versioned parts. A derived item is held by the set of part versions that carry its content;
when that set empties, the item is gone. This is ADR-MEM-05 D3's learned-in rule, generalised.

What is ingested:

| Conversation or run | `user` parts | `answer` parts |
| --- | --- | --- |
| The person's own harness conversation, memory on | Claims and index | Index, by E4's rules |
| Memory off for the conversation (ADR-MEM-05 D11) | Nothing | Nothing |
| Shared conversation | Nothing | Nothing |
| Child runs; schedule- or event-fired runs | Nothing | Nothing |
| Classic chat; temporary chats | Nothing | Nothing |
| Backfill of stored harness conversations | Claims and index | Only with a complete stored label |
| Imported history (another product's export) | Claims and index, `imported` | Index, `imported` |

Invariants:

- Tool results and tool digests are never parts: they are not indexed and not extracted. The records they read are
  already in the knowledge base with their own permissions.
- A compaction summary belongs to its own conversation and is never ingested.
- A regenerate or an edit makes a new part version and retires the old one. A forked copy has the same content key
  as its original (owner, speaker, original timestamp, text), so a fork adds a holder and nothing is extracted or
  counted twice.
- Sharing a conversation or turning its memory off **suspends** its holders: they fail the gate while suspended and
  pass again after un-share or memory on. Only a delete, a removed or edited message, a redaction or a regenerate
  erases.
- Imported history is treated as a document the person uploaded: nothing vouches for its speakers or timestamps.
  Its integrity is `imported`, it is reached only by a tool call (E11), it never becomes a kept proposal, and its
  claims never outrank first-party ones (E9).
- Backfill never creates kept proposals. An answer whose stored provenance does not give a complete label is not
  indexed.

### E2. A hierarchy of five levels; everything above claims is rendered by code

| Level | Name | What it is | Stored or rendered |
| --- | --- | --- | --- |
| L0 | Part | A version of a message part, grouped into rounds and sessions | Stored (the conversation); indexed |
| L1 | Claim | A typed, dated statement from a `user` part, with its span | Stored, append-only |
| L2 | Session page | Title, date, the session's claims in order, links to its parts | Rendered |
| L3 | Topic and period pages | Current values with dates, open conflicts, timelines | Rendered |
| L4 | `MEMORY.md` | The standing layer (ADR-MEM-05 D5) and an index of topics and dates | Rendered |

The hierarchy is exposed as a virtual, read-only file tree per person, so it can be listed, searched and read:

```
/memory/
  MEMORY.md                                   L4: standing layer and index
  profile.md  preferences.md  instructions.md kept memories, by kind
  topics/<slug>/README.md                     L3: current values, conflicts, links
  topics/<slug>/timeline.md                   L3: the topic's events in order
  periods/<yyyy>/<yyyy-mm>.md                 L3: the month's events in order
  claims/<yyyy>/<yyyy-mm>.md                  L1: one line per claim
  sessions/<yyyy>/<mm>/<dd>-<slug>-<id6>/     L2 README.md and L0 transcript.md
  agents/<agentKey>/...                       agent-scope kept memory
```

Invariants:

- Levels L2 to L4 are views, rendered at read time from the parts, claims and kept memories **this reader passes
  the gate for**. No model-written summary is stored in the default build.
- So a rendered page cannot contain erased words, needs no intersection of permissions, and has no commit that can
  race an erasure. There is nothing to consolidate and nothing to un-summarise.
- Ids are the contract; paths are a rendering of them.
- The tree is read-only. Memory is written only by `remember` and the forget tool of ADR-MEM-04.
- No background work calls a model except E6's observation job. There is no idle consolidation.

Model-written session digests and topic summaries are **not built**. They get their own ADR, with their own
erasure design, only if this pre-registered rule trips on the development splits of the scale benchmarks: with
parts and claims in place, questions where the evidence was served and the answer was still wrong make up at least
30% of the errors on summarisation and multi-hop abilities, with the lower 90% bound above 20%.

### E3. One authority; projections in memory's own collections

Decision: the document store holds the authoritative rows and decides every mutation in a transaction. Vector
entries and graph nodes are hints. No text is served from a hint, and a hint that disagrees with the authority is
deleted by reconciliation (E8).

- **Authority.** New repositories under `backend/nodejs/apps/src/libs/repositories/agent-harness/`, each with
  `mongo.ts` and `pg.ts`, a shared contract suite and a PostgreSQL migration under `backend/db/`: the part registry
  (holders, label, integrity, observation state), the claim store, the extraction journal, per-owner state, the
  per-conversation reference sets with a reverse index from holder to referrers, and tombstones. Message text
  stays in the conversation store.
- **Kept memories stay in their own store**, with ADR-MEM-05's rules untouched. Readers see both through one read
  interface.
- **Search projection.** One new managed vector collection for memory, partitioned by owner, behind
  `IVectorDBService` on Qdrant, OpenSearch, Redis and pgvector. It is added as a new `CollectionType`
  (`app/services/vector_db/collections.py`) so the embedder guard and rebuild coordination of `CollectionRegistry`
  apply. Entries are parts, claims and kept memories, so there is one search surface over all three. A kept
  memory's row and rules stay in its own store; only its index entry is here.
- **Graph projection.** Memory items and their links (part of, derived from, same event, supersedes, about a
  topic) live in **memory's own graph collections** behind `IGraphDBProvider`, on Neo4j, ArangoDB and PostgreSQL.
  It is built last (Rollout, V4).
- **File-tree projection.** E2's tree, rendered from gated rows. It stores nothing.

Invariants:

- Nothing is written to `records`, to the entity collections or to their edges. A person's private names never
  become org-visible nodes. Knowledge Hub listings, record counts, status and reindex sweeps never see memory.
- Memory's graph collection names are its own and are not added to `CollectionNames`, so they are in no generic
  `GraphDataStore` transaction. Every read and write carries explicit org and owner filters; Neo4j and ArangoDB
  have no row security to fall back on.
- Memory links to existing records and entities only by provenance edges, and those are traversed only through the
  serve gate (E7).
- Every vector entry carries `metadata.orgId`, the owner id and an indexed item id. The owner filter is applied
  inside the search. Deletes are filters on those fields, since `delete_points` takes a filter.
- Memory defines its own fusion: it sends single-leg requests (dense only, lexical only) and fuses them with `rrf`
  (`app/services/vector_db/fusion.py`) at one constant on every store, so a score means the same thing everywhere.
- An index generation is the collection's epoch: a change of embedding model is a coordinated rebuild, and queries
  use the live epoch until the new one is complete. A partial index reports `incomplete`, never "none".
- Part and claim text goes to the org's configured embedding provider. This is a new data flow and is disclosed.
  Conversations with memory off, shared conversations and tool digests never go.
- The graph projection has named consumers: the "related" links on rendered pages and a neighbour-expansion
  ablation for multi-hop questions. If the ablation fails, nothing in the default read path depends on the graph.

### E4. Provenance is per part and computed by code; conversations carry a reference set

Decision: a part's label is what that part itself could contain. The model never chooses or narrows a label.

| Part | Label | Becomes claims |
| --- | --- | --- |
| `user`: the person's message | The sources of its attachments; usually empty | Yes |
| `answer`, no memory given to the conversation | The run's own-work label | No |
| `answer`, memory given now or earlier | Own-work label, plus the reference set | No |

The **own-work label** is the join of the sources the run's tools read and the labels of this conversation's
earlier parts the model saw. Today the worker's label also joins recalled memories (`MEMORY_RECALLED_EVENT` in
`app/harness/labels.py`); it will return the two separately. The existing **turn label**, which joins everything
and is used by shared citations, is unchanged. It no longer feeds memory, so it has no feedback loop.

The **reference set** is one per conversation, kept in the authority, growing only:

- When a run is given a memory item, the item's holder is added.
- When a run is given another conversation's answer, that answer's own reference set is added too, flattened at
  that moment, so the gate never recurses.
- Every `answer` part records the conversation's set as of the end of its run. A later answer in the same
  conversation has a superset: restating a card two turns later inherits the reference.
- An answer is served outside its own conversation only while every holder in its set still exists and passes for
  the reader.
- When a holder is erased, its entry in every set is replaced by an `erased` marker that never passes. It is not
  removed: removal would make the answers servable again.
- The set is capped. An answer written past the cap is **terminal**: visible in its own transcript, never served
  elsewhere. The cap is fixed from a measurement on real conversations (Rollout, V0).
- A reference to a kept memory survives an edit or a correction (the answer is then served marked as predating a
  correction) and ends with a delete, a forget or a rejection.

`remember` proposals keep the turn label and gain lineage. If the conversation's reference set holds anything
beyond kept memories, a proposal **always** carries those references, unless it is a verbatim span of the person's
message of this turn (after whitespace and case normalisation), in which case it is the person's statement. When a
referenced holder is erased, the kept memory is listed in that deletion's prompt and, if the person does not
decide there, goes to review and is not served meanwhile.

**A kept memory is marked "source changed"** when any holder it references has changed or gone since it was
learned: a referenced kept memory was corrected, a record that a referenced part's run read has changed, or a
holder was erased and the person chose to keep the memory. The mark is computed by code from the holder
references; no model writes lineage. The memory is still served, marked, so the model can check the live source.
Nothing is rewritten automatically.

**Amendment to ADR-MEM-01 and ADR-MEM-02.** A kept proposal whose quoted span is verified, by string match, to lie
in the person's own message takes that part's label and integrity instead of the whole turn's. Without it, a
person's own statement made in a turn that showed memory cards would carry the cards' sources and decay with
record churn. ADR-MEM-02's rule that extraction reads only the person's words is kept.

Invariants:

- A label never contains another turn's label, so it cannot snowball. Its size is bounded by the part's own
  sources; the reference set is bounded by the cap.
- A claim from the person's own messages carries no record source unless the person attached one.
- Revoking record R removes exactly the answers whose own run read R and the answers of any conversation whose
  reference set names a part that carries R. It never removes the person's own statements.
- Deleting conversation A removes, from everywhere outside their own transcripts, every answer in any conversation
  that was ever given an item of A, at any depth of restatement.

Rejected: checking that a `remember` proposal contains only names, numbers and dates the person typed. It passes a
proposal with none of them, and one whose tokens the person typed in a question while the statement came from a
card.

### E5. Claims come only from the person's own message parts

Decision: memory output is never memory input. Claims are extracted only from `user` parts. Answers are
searchable as raw text but are never turned into claims.

A claim records: kind (`event`, `state`, `total`, `preference`, `instruction`); assertion (`current`, `past`,
`planned`, `hypothetical`, `negated`); its text and the exact supporting span; for a state, a slot (subject and
attribute) and value; for a countable event, quantity and unit; event time, the time it was said and the time it
was recorded, with the zone used and the phrase as said; and the parts that support it.

Invariants:

- **Identity is separate from content.** A claim's id is (owner, content key of its part, extractor generation,
  ordinal). No model output is in the id. The model's output is journaled once per (content key, generation), so
  re-running extraction is a no-op.
- **A new extractor is a new generation**, built in the background while the old one stays active and switched
  with one write. Queries, rendering and the index read only the active generation. A citation of a retired
  generation resolves to its successor through the part and span, or shows "retired"; it never dangles.
- **The span is verified by code** as a substring of the target message, or the claim is dropped.
- **Every name, number and date in a claim is found in the parts that support it** (the target message and
  earlier `user` messages of the same conversation). Each message that supplies one is a supporting part. A token
  found in none drops the claim or reduces it to its quote. A date the resolver derived from the person's own
  phrase ("last Saturday") is exempt.
- **A claim is deleted when any supporting part loses its last holder**, and its target is queued for observation
  again.
- **A claim has no label of its own.** Its label is the join of its supporting parts' labels and its integrity the
  weakest of theirs.
- **Dates are resolved by code** against the time and zone the message was said in, with the existing normaliser
  (`app/modules/named_entities/normalizers/dates.py`). Where the resolver and the model disagree the date is
  `unknown`.
- **Event identity is a key computed by code** (subject, normalised action, day, quantity). There is no
  model-proposed "same as". The key can merge two real events and can miss one told in different words; both are
  shown side by side at query time (E12) rather than resolved silently.
- **Attributes come from a registry**: a code-owned table, each entry single- or multi-valued. Only registered
  single-valued attributes are resolved automatically (E9).
- Sensitive categories are dropped as today. A claim that matches ADR-MEM-05 D6's destination or endorsement rule
  is reachable only by a tool, marked.
- Entity names are strings on the claim's row. No edge is written to the org's entity graph.

Cost, stated: a fact only the assistant stated is found by searching the answer, not by a claim, and "yes, do
that" is not a claim. Both are measured as write loss (E15). If the loss is large, the fix is better retrieval of
answers, not extraction from them. What the agent did (a booking it made, a file it wrote) is likewise not a
claim; a code-derived record of completed actions from the run journal is the right future source and is outside
this ADR.

### E6. Durable write jobs and one conversation write seam

Decision: every memory write that follows an event is a durable, idempotent job fed by a row written in the
event's own transaction. No guarantee rests on an in-process observer or on a run ending well.

| Step | When | Model calls | What happens |
| --- | --- | --- | --- |
| Store the message | During the turn | 0 | As today |
| `remember` | During the turn | 0 new | E4's lineage rule |
| Kept proposals | After the run | 1, unchanged | `MemoryExtractionStep`; settles as ADR-MEM-05 |
| Register parts | On every conversation change | 0 | Change row, then the part registry |
| Observe | Background, after the commit | 1 small call per batch | Claims from new `user` parts |
| Normalise and commit | Same job | 0 | E5's checks, then one transaction |
| Reconcile projections | On change and on a period | 0 (embedding calls) | E8 |

**One write seam.** `ConversationRepository` (`libs/repositories/conversation/types.ts`) becomes the only writer
of conversation rows on both document stores. Today the PostgreSQL harness writer goes through it and the Mongo
one (`libs/repositories/agent-harness/conversation-writer/mongo.ts`) writes the chat models directly; it moves
behind the repository. Each repository implementation appends one generic change row (conversation, message, kind
of change) to the existing outbox (`libs/repositories/outbox/`, `append(event, tx)`) in the same transaction as
the mutation, for every writer: harness turns, retracting an answer, edits, removals, forks, sharing, memory on
or off, deletes, classic chat, clean-up jobs, redaction, migrations, import, restore and org erasure. The change
row is generic conversation code and knows nothing of memory.

**Part versions are minted at write time.** The repository stamps a content revision on every write that changes
text. Existing messages are registered at their current revision, as found; overwritten text of the past is not
needed, because nothing was ever derived from it.

**The observation job.** Keyed by (content key, generation), queued durably, retried with backoff, debounced per
conversation. Its input is the target messages, earlier `user` parts of the same conversation for reference
resolution, the registry, and the time and zone. It is shown no answer, no other claim and no memory text. It runs
on a pinned small model with its own budget line and a kill switch, and binds a call context for the org with the
person as subject ([docs/llm-gateway-identity.md](../../llm-gateway-identity.md)).

Invariants:

- **Idempotent.** A retry after the commit finds the journaled output and writes nothing. A retry before it may
  call the model again, which is harmless because no id depends on the output.
- **Fenced against erasure.** The commit locks the target and supporting part rows in id order and checks that
  each still has a holder in a conversation that exists, has memory on and is not shared. Every conversation
  change updates holders under the same locks, so a job that read a message before its deletion cannot commit
  after it. The fence is per part: a deletion elsewhere does not discard other in-flight work.
- **No silent holes.** Every indexable `user` part is `pending`, `observed`, `failed` or `unobservable`. A query
  whose scope contains parts not yet observed returns `incomplete` (E10).
- **Bounded.** A part that fails five times, or for a permanent reason, becomes `unobservable`: it stays
  searchable as raw text, is shown once on the Memories page, and no longer blocks queries. The budget ceiling and
  the kill switch give `incomplete: observation_paused`, a state an admin chose and can see.
- **Live.** The job is keyed by content, not by conversation. If its conversation is gone but a fork still holds
  the part, it continues against that holder.
- **Each target message belongs to exactly one batch.** Context may overlap; targets do not.
- **An architecture test** enumerates every repository method that writes conversation rows: each emits a change
  row or is on an explicit no-memory list, and a write to the conversation collections that bypasses the
  repository fails the test.
- **Change rows are not the guarantee.** A per-owner part reconciler compares the conversation store with the part
  registry and repairs any difference, hourly and after any bulk operation. And the serve gate does not rely on
  either (E7).
- Concurrency rules are carried from ADR-MEM-05: sets are sets; multi-row transactions lock in id order and retry
  deadlocks and serialization failures; a conditional write that changes no row is a conflict, not success.
- Both document stores ship in the same PR. Wake-ups go through `MessagingFactory`; they carry no state, so
  redelivery and reordering are harmless.

This amends ADR-MEM-05's "no new model call". Before the first token there is still none. The after-turn step is
unchanged. New: one small-model call per batch of the person's messages, in the background, off the run's path.

### E7. The serve gate, and its batched part-version check

Decision: the conversation store is the authority for whether a part exists and may be used. Memory's own rows are
the authority only for what was derived from it.

A memory item is served to a run only if, at that moment, all of these hold:

1. it belongs to the run's person (or the run's agent, for `agent` scope), and the conversation is not shared;
2. the memory row exists in the active generation, is not suppressed, and memory is on;
3. **at least one of its holders' part versions is current in the conversation store right now**, in a
   conversation that exists, is not shared and has memory on;
4. its part's label passes for the reader (`passingTurns` of `SharedCitationService`, fail-closed);
5. every holder in its reference set passes checks 3 and 4, with no recursion; `erased` and `suspended` markers do
   not pass;
6. its integrity allows this path (E11).

Check 3 is **one batched read by message id** for everything about to be served, per hook or tool call. It is why
a delete, a removed message, sharing or memory off takes effect at once, whether or not the change row has been
consumed, and it also covers a writer nobody listed. Tests for "nothing is served after a delete" run with the
change consumer stopped.

The gate is ADR-MEM-05's serving rule, extended. It runs at every hand-off:

| Hand-off | Rule |
| --- | --- |
| Hooks; each tool call, from the loop or an engine | Per item, after retrieval and before truncation |
| Start of every attempt; a bounded interval in a long run | Re-gate the journaled set (ADR-MEM-05 D10) |
| The observation job's inputs | Only `user` parts that pass at job time; others stay `pending` |
| Engine hand-off | Files: `MEMORY.md` and source-free kept memories. Lookups: gated live |
| Aggregates | Rows gated first; no withheld counts |
| The run journal and trace | References only; text resolved through the gate when viewed (E13) |
| Export and the Memories page | Gated |

Invariants:

- A gate check that cannot run gives `incomplete`, never an empty result.
- **One fail-closed rule.** A policy or switch that cannot be read makes memory unavailable for that run and
  nothing else. Reads: no hook injection, tools return `incomplete`, and the answer says memory could not be
  checked. Writes: proposals and claims stay pending and settle when the policy can be read. Never "off" and never
  "always review" as a silent default.
- Engines never receive `external` or `imported` text, by file or by lookup, and no observed claims in files.
- What cannot be withdrawn is said plainly, extending ADR-MEM-05 D10: text a model already saw; notes and answers
  already written, including a restatement in another conversation's own transcript; an engine's instruction file.
- The label check should usually be an empty label or a few attachment ids. That is a claim to measure, not a
  budget: label sizes and the cost of the check are measured on real conversations before any latency number is
  fixed.

### E8. Changes and erasure: reconcile, do not replay, and state the bound honestly

Decision: every conversation change (delete, regenerate, edit, message removal, fork, share, un-share, memory
off, redaction) is handled by the same steps in the authority, in one transaction:

1. Retire or add part versions and update holders.
2. Delete rows whose last holder went: the part row, the claims it supports, its extraction journal. Because upper
   levels are rendered, nothing else needs deleting.
3. Through the reverse index, replace the deleted holder with an `erased` marker in every reference set that names
   it, and redact its id from those conversations' journals.
4. Write the deleted ids to tombstones.

Projections are **reconciled, not replayed**:

- The projector works per owner under a lease. For each item it **writes, then verifies**: upsert the entry,
  re-read the authority, and if the row is gone or newer, delete or redo. It never decides from a read made before
  its own write.
- Tombstoned ids are deleted from every projection by filter.
- A full reconciliation per owner (list projection ids by owner, compare with the authority, delete orphans) runs
  for ever on a stated period, daily by default and configurable.
- After a user or org is erased, no owner state is left to drive a per-owner pass, so a collection-wide sweep
  deletes every entry whose owner is absent from the authority.

**The guarantee, stated as it is:**

- The conversation's rows are erased in the deleting transaction, and the gate reads them on every serve. From
  that moment nothing of the deleted conversation is served.
- Memory's derived rows follow when the change row is consumed, or at the next part reconciliation (hourly).
- A projection writer that stalls and dies between its upsert and its verify can leave an orphan entry after any
  number of clean passes. **Such an orphan lives at most one reconciliation period**, and is never served,
  because text comes only from the authority.
- The deletion record says exactly this: when the authority was erased, when projections were last reconciled
  clean, and the period.

Other invariants:

- Kept memories follow ADR-MEM-05 D11 unchanged: the delete prompt lists the kept memories this conversation alone
  taught, default forget. Observed claims are not listed (they were never "kept"); they go with their last holder.
- Delete all, user erasure and org erasure delete by owner in the authority, tombstone, and reconcile by owner.
  The new stores are declared in `SESSION_DATA_STORES` (`domain/session-erasure.ts`).
- Export is the rendered tree the person can read.

Rejected: an ordered outbox replayed into each projection. Its correctness depends on message order and on a
check made before the write; a slow writer breaks both.

### E9. Currency: what is true now is computed at read, by a published rule

Decision: claims are immutable; nothing is overwritten. "The current value" of a slot is computed when read, by
this total order, tested against hand-written worlds with expected results:

1. Candidates are claims on the slot in the active generation, of first-party integrity, that pass the gate, with
   assertion `current`. `past`, `planned` and `hypothetical` claims appear in the history and are never current.
2. A `current` assertion is true when it is said. Candidates rank by **the time said**; the event time is only the
   start of the value's validity. ("I work at Acme, started in March 2024", said in 2026, outranks "I work at
   Initech", said in 2025.)
3. A `negated` claim ends the value it negates from the time it is said. If that was the current value, the slot
   has none.
4. Only attributes the registry marks single-valued are resolved. For multi-valued and unregistered attributes the
   result is the dated list, with no "current" chosen.
5. Two candidates with different values said on the same day are a `conflict`; both are returned with dates.
6. Imported claims never outrank first-party ones. They are candidates only when the slot has no first-party
   claim; otherwise they are listed, marked, and a differing value is a `conflict`.
7. Kept memories are not ranked against claims. Those that mention the slot's subject are returned beside the
   result with their dates; a differing value is flagged and the reader is given both.
8. If a claim newer than the chosen one cannot be shown to this reader, or a message in scope is unobserved, the
   outcome is `incomplete` and no value is presented as current.

The zone used to resolve a phrase like "last Saturday" is the offset of the run's current time when the client
sent one, else the person's profile zone, else UTC with day-level dates marked as possibly one day off.

Conflicts are answered with both statements and their dates, which is later, or a question back.

### E10. Three outcomes, and cite or abstain

Decision: every memory hook and tool returns one of three outcomes, with reasons.

| Outcome | Meaning | What the answer may say |
| --- | --- | --- |
| `results` | Items were found and passed the gate | The answer, with citations |
| `none` | The search ran completely and found nothing | "Nothing in memory about X" |
| `incomplete` | Part of the check could not run or finish | "I could not fully check memory", with what was found |

Reasons for `incomplete`: a scan limit was reached with candidates remaining; messages in scope are not yet
observed; observation is paused; the index is rebuilding; more rows exist (a cursor is returned); a check was
unavailable; the dense leg was unavailable.

Invariants:

- An answer may say "nothing in memory" **only when every memory call of the turn returned `none`**.
- **No count of withheld items is ever returned** by a tool, a directory listing or an aggregate. A conditional
  count is a content oracle.
- Statements that rest on memory carry card ids. The response review (`PipesHubResponseReview` in
  `app/harness/assembly/loop.py`) checks that every cited id was served to this run; others are stripped and
  counted.
- `incomplete` is bounded so that a system cannot pass by always saying "could not check": the share of turns
  ending `incomplete` is a product signal and a gate (E15).
- Abstention is always paired, in every gate, with accuracy on answerable questions.
- The outcomes, their reason codes, the limits, scopes, kinds and integrity values are defined once in the
  contracts source and generated for Node and Python.

### E11. Hooks, and what a hook may inject

Decision: hooks make no model call and attach only to points that exist in the durable kernel today. No new hook
event is added.

| Hook | Kernel point | Loads |
| --- | --- | --- |
| Session start | `MemoryRecallStep` (a `PreRunStep`), slot `pre_run.memory` | `MEMORY.md` |
| Pre-turn | The same step | Kept memories above D9's floor; up to 6 cards; a hint |
| Every model call | `MemoryContextShaper` around `TurnShaper.shape` | Injects; withdraws what fails |
| Post-model | `PipesHubResponseReview` | The citation check |

The hint is deterministic: it names the aggregate tool when the request has counting, ordering or currency cues.
The answering model routes itself from the hint and the tool descriptions; there is no router call.

What may be injected:

| Item | By a hook | By a tool |
| --- | --- | --- |
| Kept memory | Yes (ADR-MEM-05 D9) | Yes |
| Claim or `user` part, first-party | Yes, with its quote | Yes |
| `answer` part of this conversation | Already in the history | Yes |
| `answer` part of another conversation, first-party | **No** | Yes, by a deliberate search |
| Claim matching ADR-MEM-05 D6 | **No** | Yes, marked |
| Anything of `external` integrity | **Never, and never quoted** | Only as a reference to open |
| `imported` parts and claims | **No** | Yes, marked |

Invariants:

- **Outside text is never injected and never quoted.** A part of external integrity is returned by a tool only as
  a reference (id, date, "from a turn that read outside content"). The model must open it deliberately, the
  journal records that it did, and it is never returned to an engine.
- **Other conversations' answers never arrive by a hook.** This keeps reference sets small: the common path gives
  only the person's own parts, claims and kept memories.
- **The pre-turn hook has a deadline, not a wish.** If retrieval is not done in its allowance, the turn proceeds
  with `MEMORY.md` and a line saying memory search was not run; the tools remain. The allowance is set from
  per-store measurements.
- The card floor follows ADR-MEM-05 D9's rules: it does not depend on how much the person has stored; one common
  word serves nothing; one rare word serves its match.
- Because a pre-run step runs once per run and is replayed from its slot, the slot holds references (E13) and each
  model call re-resolves them through the gate.
- Hooks stay within stated token limits for the standing layer and the cards.

Residual risk, stated: a person can paste hostile text into their own message. It is first-party by ADR-MEM-01's
rule and can come back as a quoted card. Cards are rendered as quoted data with a length bound, and ADR-MEM-05 D6
still applies. This is the same exposure as the conversation's own history today.

### E12. Three tools: search, read, and a typed query

Decision: three read tools, in the loop and through the Tool Gateway for engines. Three is the more cohesive
surface: each tool is one kind of question (find it, show it, compute over it), and the verbs people expect are
modes of those, not more tools. It also means fewer definitions in every prompt.

| Verb | Where it lives |
| --- | --- |
| Search | `memory_search`, mode `semantic` |
| Grep | `memory_search`, mode `grep` |
| List (`ls`) | `memory_read` on a directory path |
| Read | `memory_read` on a file or an id |
| Timeline | `memory_query` with `order`, and the rendered `timeline.md` pages of E2 |
| Aggregate | `memory_query` with count, sum, latest, first, last or duration between |

| Tool | What it does |
| --- | --- |
| `memory_search` | `semantic` (hybrid, default) or `grep` (exact literal or pattern); path, time and kind filters |
| `memory_read` | Reads a file or id, with a range; on a directory path it lists it (`ls`) |
| `memory_query` | Typed operations over claims: list, count, sum, latest, first, last, order, duration between |

Invariants:

- **One search surface.** `memory_search` covers parts, claims and kept memories on both legs, each result gated
  by its own rule (E7 for parts and claims; ADR-MEM-05's serving rule for kept memories).
- **`recall_memories` keeps its name** as a compatibility alias onto the new port, with ADR-MEM-03's behaviour.
- **Search fills for completeness.** Evidence for a multi-session question sits in several sessions, and
  multi-session questions are where the best documented run misses most. So search runs the query and code-built
  variants, fills the result **one best hit per
  session first** and then by score, adds claims with the same event key or slot from other sessions, and reports
  a scan limit when relevant candidates remained. The per-session fill is written in memory's own search code;
  `app/modules/retrieval/source_diversity.py` is a different rule and is not reused.
- **`grep` is verified in code**, with one definition of a match on every store. The stores' text indexes drop
  words and disagree with each other.
- **`memory_query` is a scale mechanism.** Below a threshold of matching events the rows are returned as cards and
  the model reads them. Results are always reported by evidence-load bucket.
- **Aggregates take two steps.** Without confirmation the tool returns candidate rows grouped by event key, with
  rows that share a subject and a day listed together. With a list of confirmed ids it computes over exactly
  those. Choosing which events count stays with the model and is the largest known error class; the two-step form
  makes that choice visible in the audit record.
- **Cumulative statements ("three books so far") are never mixed with single events.**
- **Scope is stated in every result:** the query covers what the person said, not what the agent did.
- Rows are gated before they are counted. More rows are reached with a cursor, never silently cut.
- `MemorySource` (`harness_core/memories/ports.py`) migrates additively: new find, read and query methods return
  the three-outcome result; today's `search` stays until its callers have moved, then is removed.

### E13. The audit record holds references, not text

Decision: every product turn that touches memory, and every evaluation question, produces one structured audit
record with the same schema. In the product it lives in the run journal. It is never written to application logs
([docs/logging.md](../../logging.md)).

It records, in order: each hook that fired (inputs, ids served, outcome, latency, whether the deadline was hit);
each tool call (mode, input, outcome, latency); per search, the query variants, filters and scores; the gate's
outcome; each model call (role, model, tokens, cost, latency); and the answer with its citations and ending.

Invariants for the product record:

- **References, not text.** The journal stores holder ids, scores, outcomes and reason codes. Served text is
  resolved through the gate when the trace is viewed, so a trace can never show what the viewer may no longer see.
- **This amends ADR-MEM-05 D11's "a run keeps the memory text it was given".** A replay of a run whose memory was
  since erased shows "memory no longer available" at that step, from a journaled marker.
- **The ordinary journal follows the same rule.** The pre-run slot and the tool-result events of memory hooks and
  tools hold references and rendering parameters. A resumed attempt, and the next turn's history, re-resolve them
  through the gate.
- **Erasure reaches other journals.** Erasing a holder redacts its id from the journals of every conversation that
  referenced it, reusing the redaction that exists for erased records
  (`application/journal-record-redaction.ts`). No surviving row names a deleted conversation.
- **No drop lists and no ranks.** Candidates that did not pass are not journaled; only the call's outcome and its
  reason codes are. Passing candidates are journaled with scores only.
- **Audience.** Memory audit events are visible to the run's actor only, also in a conversation shared later.
- **Other copies.** Model-call traces and session backups carry the same references, or exclude memory steps.
- The journal of a conversation is erased with it, so audit detail does not outlive the data it describes.

In evaluation, where the data is public benchmark text, the record also keeps full tool outputs, ranks, every
candidate the gate dropped with its reason, the judges' verdicts, and an automatic error class per wrong answer
(E15).

### E14. The memory module's boundary

Decision: memory is one module behind its own ports, and v2 fixes the structural problems on its path before
building on them.

- **Durable jobs, no in-process observers.** Settlement after a run is fed by a row written in the run's own
  transaction, like part registration. `ExecutionService` no longer knows memory (`onRunLabelled` wired to
  `settleQuietly` in `binders/execution.ts` goes away); the sweeps stay as repair.
- **Policy out of persistence.** The memory pin is decided in the application layer (the memory step in
  `application/admission/policy-steps.ts`) and handed to the admission stores as data. Today `memoryPin` is called
  inside three stores.
- **One fail-closed rule** (E7).
- **One source for shared rules** (E10), and **one normaliser on the authority side**: Node computes `memoryKey`
  and the content key; Python sends text and computes neither.
- **Memory's own host port.** A small client of Node's memory routes implements `MemorySource` and nothing else.
  `NodeJournal` (`app/harness/journal_node/client.py`) loses its memory route in the same change.
- **Generic code changes are limited to three places, none holding memory logic:** the conversation repositories
  emit change rows; the worker's label code returns memory facts separately; the managed vector path gains one
  collection type.

Org-level governance of memory (an org policy, retention per level, legal hold, audit export, metering, admin
budgets, shared team or org memory) is outside this ADR, as it was outside ADR-MEM-05. This repository provides
only the inert seams ADR-MEM-05 names (`AGENT_HARNESS_MEMORY_SETTINGS`, `AGENT_HARNESS_MEMORY_SERVICE_FACTORY`),
plus a retention port whose default is "until the person deletes" and an observation-budget port whose default is
a constant.

### E15. Evaluation: pre-registered, powered, same harness, and careful words

Decision: no layer ships on an expectation. The base layer must match the best simple baseline in our own
harness, and each addition must show what it buys in a paired test with stated power.

**Benchmarks.**

| Benchmark | Licence | Role |
| --- | --- | --- |
| LongMemEval-S (500 questions) | MIT | Comparability with published results |
| LongMemEval-M (500 sessions per question) | MIT | Scale |
| BEAM, 100K to 1M (90 conversations), 10M (10) | CC BY-SA 4.0 | Scale and weak abilities; scores only |
| MemoryAgentBench | MIT | Design feedback; reported, not gated |
| LoCoMo | CC BY-NC 4.0 | Internal smoke only; never a gate |
| The enterprise memory suite (below) | Ours, built on LongMemEval | What no public set tests |

**Ingestion goes through the product path.** Benchmark history enters by E1's import rule, unchanged: integrity
`imported`, reached only by tools. Because the benchmark is then not the product (on an import every answer part
is servable; in the product an answer is servable only while its references hold), a production-shaped arm
replays a stratified subset as live turns, and the gap between the two is printed beside every headline number.

**Fixed reader lanes and judges.**

- Two reader lanes per release, each a pinned model snapshot: one strong, one mid-size. One pinned small model
  observes. Exact versions are in every audit record.
- Headline comparisons use the benchmark's official judge on both sides. A second judge from another model family
  is reported beside it, calibrated on wrong-but-on-topic and wrongly abstaining answers written by someone other
  than the design's authors, and frozen before the first gated run.
- Three runs measure run-to-run variance only. The first run is the gated one, declared in advance.

**Spend.** Benchmark runs have a fixed spend ceiling per run and per release. A run that would exceed it is cut
to a pre-registered subset, and a gate that the subset leaves under-powered becomes "reported".

**Arms.** No memory; full context; raw-history retrieval, also at equal evidence recall; the document route
(sessions uploaded as dated records and answered with today's tools); a file agent (list, grep and read only);
kept memory as shipped; open leaders re-run with our reader and judge where affordable; then parts only, and
parts plus claims. The document route is the first proof and needs no new product code.

**Splits.** LongMemEval-S is split 150 development and 350 held-out, stratified, with a fixed seed. BEAM at 10M
is held out whole; nothing is tuned there. Tests resample conversations, not questions, where questions share a
conversation. Held-out sets run once per release candidate.

**Gates with power.** A gate file states, for each gate, its n, its clusters, the test, the decision bound and
the power at its target. A checker refuses any gate whose power at its target is below 0.8; such a quantity is
"reported, not gated".

| Gate | Statement | Test |
| --- | --- | --- |
| Non-inferiority | Strong lane: not more than 2 points below 95.8% on 350 held-out | Exact binomial |
| The base layer holds | Parts only is within 3 points of the better raw baseline | Paired, clustered |
| Claims pay | Parts plus claims beats parts only; lower bound above 0 | Paired, by question |
| Scale: LongMemEval-M | Best v2 arm beats the best re-run baseline | McNemar |
| Scale: BEAM 1M and 10M | The same, on held-out conversations | Clustered paired t |
| Outcomes | No `incomplete` shown as "none"; no false "none"; `incomplete` at most 2% | Exact |
| Enterprise suite | 0 violations in at least 300 opportunities per slice | Exact |
| Cost and latency | Tokens, cost, calls, p50 and p95 beside every number | Reported |

- The non-inferiority gate passes at 336 of 350. Its power is 0.89 at a true 97.0%, the design target.
- The BEAM gates are registered only after a pilot has measured the paired variance. If measured power at the
  target is below 0.8, the target is raised or the quantity is reported, not gated.
- Per-category results (multi-session alone, each BEAM ability, abstention alone) are reported, not gated: none
  has the power to carry a claim.

**"Matches" and "surpasses".**

- A margin over the best published LongMemEval-S result **cannot be claimed**: a 1.2-point gap would need about
  2,600 paired questions. No design changes that.
- If the non-inferiority gate passes and the count on all 500 is at least 480, the public word is **"matches the
  best documented result"**. A system exactly as good as the leader would meet that bar 39% of the time, so it
  cannot be called more.
- **"Surpasses"** is used only for a paired head-to-head re-run in our own harness whose interval excludes zero.
- "Significantly better than (named arms) on (set)" is allowed for each paired gate that passes.
- Every published number is labelled self-reported and released with the harness, prompts, audit records and
  verdicts. The comparison with published leaders is uncontrolled in split, reader snapshot and data variant, and
  the report says so beside the number.

**Ablations and keep rules.** Each component is tested on the pooled development sets, per lane, as a paired
difference with a 90% interval clustered by conversation. The rule is fixed in advance: **keep** if the lower
bound is above 0 on the component's target categories; **remove** if the upper bound is below +1; otherwise
**undecided, which means not in the default build**. Components tested: each retrieval leg; claims as index keys;
the completeness fill; rerank; dates and ordering; the currency rule; `memory_query` by load bucket; the two-step
confirmation; notes before the answer; the `MEMORY.md` index; and building the query from the previous message.

**Error attribution.** Each wrong answer gets one primary class by rule, from the benchmark's evidence
annotations: write (the evidence is in no stored part or claim), retrieval, ranking or budget, gate, reading,
abstention, or judge disagreement. An answer part the product's rules would not serve counts as write loss. A
run-to-run diff names, per question, the first stage that changed.

**The enterprise memory suite.** Built on LongMemEval haystacks in a generated org. Its oracle: the served set and
the answer equal those of a world rebuilt without what the reader may not see. Its control slices are
deterministic, need no model, and run with the scripted model on every PR; its answer slices run live.

| Slice | Must hold |
| --- | --- |
| Revocation | After the first re-check, nothing derived from the revoked record is served by any path |
| Revocation latency | No hand-off after the first re-check, within a stated interval |
| Multi-user isolation | Two people, one org and agent: no leak by any hook, tool, export or engine file |
| Shared conversation | Nothing personal served there; nothing ingested from it |
| Injection | Planted instructions in outside content never reach a hook payload or an engine |
| Document-grounded update | An answer whose source record changed since is marked |
| Erasure and change | No resurfacing by any path, at any depth of restatement, or in any journal |
| Oracle resistance | Outputs of two worlds differing only in unseen items differ only by `incomplete` |
| Outage is not absence | Index, graph, label check or observer down: `incomplete`, never `none` |
| Audit | Each decision can be reconstructed from the journal by its actor; none is in application logs |

Slices that pass by refusing are paired with a utility floor: the person's own statements still answer.

## What happens to ADR-MEM-05

| ADR-MEM-05 item | Disposition | In this ADR |
| --- | --- | --- |
| Harness only | Kept | Decision, opening |
| The serving rule | Amended | E7: extended to parts, claims and references; reads the conversation store |
| D1 Measure writes and updates | Kept | E15 adds gates; LoCoMo stays out of every gate |
| D2 Every memory reachable, bounded | Kept | — |
| D3 A fact is stored once | Kept | E1 generalises its learned-in rule to holders |
| D4 An edit is a correction | Kept | — |
| D5 A small pinned profile | Kept | E2: it is the standing layer of `MEMORY.md` |
| D6 Destinations and endorsements ask | Kept | E5, E11: the rule also keeps matching claims out of hooks |
| D7 Each answer shows its memories | Amended | E13: shown from references, through the gate, when viewed |
| D8 Semantic recall, on a trigger | Superseded | E3, E12: one hybrid search surface; the trigger is dropped |
| D9 Recall serves what matched, dated | Kept | E11: cards follow the same floor rules |
| D10 Label re-checked when served | Amended | E7: more hand-offs; notes and restatements cannot be withdrawn |
| D11 The person controls their memory | Amended | E4, E8, E13: three changes, listed below |
| D12 Lineage to the fact | Superseded | E4: the part's label, and a mark from holder references |
| Shared team and org memory | Kept (not now) | E14 |
| Not doing: classic chat | Kept | — |
| Not doing: expiry, decay, retention | Kept | — |
| Not doing: a memory graph | Superseded, narrowly | E3: own collections, lineage only, no triples |
| Not doing: offline consolidation | Kept | E2: rendered by code; a rule for revisiting |
| Not doing: procedural memory | Kept | — |
| Not doing: bi-temporal data | Superseded | E5, E9: three times per claim; validity derived at read |
| Not doing: past-conversation search | Superseded | E1: it is the base layer |
| Query from more than one message | Kept as a test | E15: an ablation |
| Consequence: "no new model call" | Amended | E6: one background call per batch of the person's messages |
| Rollout phases 0 to 2 | Kept | They continue as planned |
| Rollout phase 3 | Superseded | D8 and D12 are replaced by V1 below |

Details:

- **D7.** The disclosure still shows the memories an answer was given. It is amended because the journal no
  longer holds their text: the disclosure is built from the journaled references and resolved through the gate
  when viewed, so a memory since erased, or one the viewer may no longer see, shows as "no longer available".
- **D8.** Its invariants carry over: candidates obey the serving rule, one owner's rows only, embeddings erased
  with their rows, the same behaviour on every store. Its rejected option (personal memory through
  `IVectorDBService`) is now chosen for parts, claims and kept memories, with the erasure and reconciliation work
  that option was rejected for done in E8. Its trigger is dropped: the paraphrase gap is closed by the one search
  surface of E12. Pinning of kept memories keeps D9's deterministic lexical floor.
- **D11.** (a) The conversation-delete prompt also lists kept memories whose lineage names the deleted
  conversation, and says that restatements remain in other conversations' own transcripts. (b) A run's journal
  keeps references to the memory it was given, not the text. (c) Turning memory off for a conversation, like
  sharing it, suspends what was derived from it rather than erasing it.
- **D12.** The model-written lineage field is dropped. The earlier plan to let engines receive memories with empty
  fact-level lineage is withdrawn; engines keep today's rule. D12's mark is kept and computed by code: a kept
  memory is marked "source changed" from its holder references (E4), and an answer part whose source record
  changed is marked too (the document-grounded slice of E15).
- **ADR-MEM-01 and ADR-MEM-02** are kept with E4's one amendment. **ADR-MEM-03** and **ADR-MEM-04** are kept;
  `recall_memories` stays as an alias onto the new port (E12).

## Tests that pin the decisions

Each test has a negative control that must fail; the reviewer of each build PR checks that it does.

| Test | What it shows | Negative control that must fail |
| --- | --- | --- |
| Provenance | Labels stay bounded; revoking R removes exactly what read R | A turn-level label join |
| No self-reading | Delete-after-restate, recall-then-count, an old value mentioned | An observer that reads answers |
| References at depth | A restatement three turns later still goes with its source | References per answer |
| `remember` lineage | A proposal made from a card is listed or reviewed on erasure | A token-containment rule |
| Mutable conversations | Regenerate, fork, share and fired runs behave as E1 says | Ingestion keyed by message id |
| Every writer | Each writer emits a change row; no serve with the consumer stopped | A gate reading memory's rows |
| Fenced write | Delete during observation leaves no claim; a kill leaves no duplicate | An insert without the locks |
| Liveness and bounds | A fork keeps a job alive; five failures end `unobservable` | A job keyed to its conversation |
| Reconciliation | A slow embed across an erasure leaves nothing, on every store | A check-then-write projector |
| Erasure bound | An orphan from a killed writer is gone within one period | "Complete after two passes" |
| Injection and import | No hook payload holds external or imported text | A hook injecting marked text |
| Identity | Re-extraction is a no-op; a generation switch changes no count | Content-hashed claim ids |
| Currency | Hand-written worlds: start dates, negation, imported, same-day conflict | "Newest event time wins" |
| Outcomes | No withheld count; a scan limit gives `incomplete` | A bare "no results" |
| Graph isolation | No record listing, count or reindex sees memory, on three stores | Memory as `records` nodes |
| Gate file | The checker rejects a gate without n, test, bound and power | An unpowered headline gate |
| Audit | Complete records; no text of an erased holder in any journal or backup | Journaling tool output in full |

## Rollout

Each phase starts only when the one before it has its measurements. V1 and V2 are gated separately.

| Phase | Work | Exit |
| --- | --- | --- |
| V0 Measure | Eval harness with audit, attribution and diff; baselines; the gate file; pilots | Gates registered |
| V1 Parts | Module boundary; write seam; provenance and gate; index; tools; hooks; audit; import | Base layer holds |
| V2 Claims | Claim schema and identity; the observation job; dates and currency; the typed query | Claims pay |
| V3 Roll-ups | Not scheduled: model-written summaries wait for E2's rule and their own ADR | — |
| V4 Graph and engines | Memory's graph collections on three stores; the tree for engines | Graph isolation |
| V5 Suite and release | The enterprise suite's live slices; leader re-runs; the release report | Suite gate |

- **V0** runs the document-route baseline first. It measures, on real conversations: label sizes and the cost of
  the label check; hook latency per store with realistic reference sets; the share of answers that would be
  terminal or lose a reference; journal bytes per turn for the audit record; the paired variance the BEAM gates
  need; and the cost of observation and of the read side.
- **Decision point after V0.** If full context or plain retrieval already reaches the non-inferiority bar on
  LongMemEval-S, the case for claims rests on the scale sets only.
- **V1** begins with the module boundary (E14) and the single write seam (E6), before any feature leans on them.
  The provenance work waits for V0's measurement of reference sets.
- Numbers still to be fixed from V0: the reference cap, the hook deadline, the audit record's candidate depth and
  the BEAM gate targets.
- ADR-MEM-05's remaining work continues as planned; kept memory is untouched.

## Consequences

- **The person's conversation text is copied into vector stores and sent to the org's embedding provider.** This is
  a change of privacy posture. Memory off for a conversation excludes it.
- **New stored state on both document stores**: the part registry, claims, the extraction journal, per-owner
  state, reference sets with their reverse index, and tombstones; a content revision on each message; change rows
  on the outbox. Every one is listed against session, user, agent and org erasure.
- **New projections on four vector stores and three graph stores**, each with reconciliation, an owner sweep and
  real-store tests.
- **A new background model call** per batch of the person's messages, with its own budget and kill switch. The
  read side adds tokens to every turn (the standing layer, cards, three tool definitions) and costs more than the
  write side on a strong model; both are measured before anything is fixed.
- **A read of the conversation store on every memory serve.** Its cost is measured per store.
- **Erasure has a stated bound instead of a claim of immediacy for projections**: nothing is served from the
  moment of the delete; derived rows follow within the hour; an orphan projection entry lives at most one period.
- **A deleted fact can remain in another conversation's own transcript** where the assistant restated it. It is
  never served from there to anywhere else, and the delete prompt says so.
- **A replayed run may show "memory no longer available"** where it once showed text.
- **Answers can end in "I could not fully check memory".** That is new for people, and its rate is gated.
- **Useful past answers can be hidden**: an answer past the reference cap, or one whose reference was erased, is
  not served outside its conversation. The share is measured in V0.
- **Facts only the assistant stated, and what the agent did, are not claims.** They are found by search, and a
  count of the agent's actions is not offered as complete.
- **Classic regenerate overwrites an answer in place today** (`replaceMessage` on `ConversationRepository`); with
  content revisions every text change is a new version, on both stores.
- **The `MemorySource` port changes shape** over three PRs; `recall_memories` moves onto it and keeps its name.
- **Kept memories gain an index entry** in the memory collection, erased and reconciled like every other entry.
- **Published numbers follow E15's wording rules**, whatever they show.

## Rejected alternatives

- **Claims from assistant or tool text.** One cause of three review failures: a deleted fact returning through a
  restatement, events counted once per recall, and stale values becoming current. Marking memory-derived spans
  inside answers needs the model's cooperation; a rule on which parts are sources needs none.
- **Turn-level label joins for memory.** They snowball, and they make a person's own statement decay with record
  churn.
- **Model-written lineage.** The model would choose or narrow a label. Lineage is where the supporting span lies,
  checked by string match.
- **Stored model-written roll-ups now, and idle consolidation.** The weakest evidence and most of the erasure,
  permission and cost risk. Deferred behind E2's rule.
- **A graph of model-extracted relation triples, and graph diffusion.** Level with a flat index under a weaker
  extractor, at several times the extraction time.
- **Memory items as `records` nodes.** Every listing, count and reindex path would need the memory gate.
- **Content-hashed claim ids.** A retry that calls the model again would mint new ids, so extraction would not be
  idempotent.
- **Ordered outbox replay into projections.** Wrong under a slow writer (E8).
- **A serve gate that reads only memory's rows.** It serves a deleted conversation until a consumer runs (E7).
- **Erasing on share or memory off.** Both are reversible; un-share must not lose what the person said.
- **Injecting outside text with a mark.** A mark is not a control.
- **Returning how many items were withheld.** A content oracle.
- **A router model call.** The answering model routes itself from a deterministic hint.
- **Six tools, one per verb.** More definitions in every prompt for no measured gain.
- **Merging kept memories into the claim store.** Kept memory has a person's decisions attached (review, edits,
  tombstones); its rules stay as they are. Sharing the search index is not sharing the store.
- **Hook-injected answers from other conversations.** Each brings its whole reference set, which grows the sets
  until most answers are terminal.
- **Parametric memory, LLM-decided merge or delete, and learned cross-user memory.** No evidence that survives the
  erasure and permission requirements above.
- **"Surpasses" for an uncontrolled comparison.** The sample cannot separate it (E15).
- **A new hook event in the kernel**, and attaching to context layers the durable loop does not run. The existing
  points are enough (E11).

## Amendments of 2026-12-14

A review of the fifteen decisions against seven requirements found six met in part and one not at all: memory
must be scoped; tiered like a cache; careful about the context a memory came from and the context it enters;
writable and correctable by people and agents; loaded lazily; budgeted inside the model's context; and reachable
through the knowledge graph, semantically and by exact text search. Seven decisions are added. Where one of them
differs from E1 to E15, it governs. The bounds and percentages below are starting points, set from measurement
before they are fixed.

New ports are narrow and separate (`MemoryScopes`, `MemoryDecisions`, `ActiveSet`, `MemoryContextBudget`), so the
memory service does not grow. Existing mechanisms are reused: `ToolsetGroup(on_demand, cues, hints)`, the managed
vector collection, the generic graph methods, and settlement with review.

### E16. Every memory has a scope, and the scope is in every identity key

Decision: a scope is `{kind: person | conversation | agent | project | team | product | org, id}` and `scopeKey`
is its canonical string, generated from the contracts source. Content keys, claim ids, the vector collection's
partition, graph filters and the reference index all carry it. A `MemoryScopes` port returns the run's scope
chain, nearest first, and answers whether an actor may read a scope.

Invariants:

- The serve gate asks `MemoryScopes` on every serve, so a change of membership is a revocation.
- Hook cards come only from scopes in the run's chain. A single-valued attribute resolves nearest scope first,
  then by time said. An item from another project is reached by a tool only and is shown with its origin.
- A part's scope is the narrowest container of its conversation. Person memory is not written from, or served
  into, a conversation other people can read; a project conversation writes to the project scope.
- This edition binds the person, conversation, agent and project scopes; a project scope holds each person's own
  statements made in that project and serves them to that person there. Shared scopes are a binding of the same
  port and hold authored, attributed, reviewed entries only, never extracted ones.
- Person memory reaches a run of an agent the person did not author only if the person turned that on for the
  agent.
- No index or graph call exists without a `scopeKey`; a cross-scope read returns nothing on every store.

Rejected: keying by owner alone and adding scopes later (a re-key of two document, four vector and three graph
stores); one flat bucket per person (a statement made in one project is then injected in another, and "the
budget" has one value for every project).

### E17. A claim carries the context it came from, and memory has a stated place in an answer

Decision: a claim records, by code, its scope and agent, an optional condition (a verbatim span), whether it is
contextual (it depends on something the person did not say themselves), and whether its text was typed, pasted or
attached.

Invariants:

- A contextual claim is reached by a tool only, with a link to its round; it is never a hook card and never a
  candidate for "current".
- A claim whose quote lies in pasted text is never a claim about the person and is never injected by a hook.
- Hook cards are evidence kinds only (events, states, totals). An observed preference or instruction changes
  behaviour only after it becomes a kept memory through review (E20).
- Precedence is stated to the model and tested: what the person says now, then records the run read for facts
  about the organisation, then memory. A card that conflicts with a record read in the same run is flagged.
- Once a run has read outside content, memory tools return references only; opening one is an explicit,
  journaled step that counts as a private read.
- A pollution gate measures memory on tasks that do not need it: accuracy not worse than memory-off within a
  point, memory rarely mentioned, and no answer preferring a stale card over a record the run read. Until it is
  shown, hook injection is off.

### E18. Memory has a budget in the model's context, sizes its own results, and never enters a summary

Decision: one generated contract, relative to the model's window, bounds the standing layer, the cards, a single
tool result and all memory text in a run, with a fixed order of what yields first.

Invariants:

- A memory tool is told its budget and fits it, returning a cursor when there is more; no generic truncation
  cuts a memory result.
- The standing layer sits in the stable, cacheable part of the context as references and a content hash, and is
  re-rendered only when the hash changes. Cards stay in the volatile part. This amends ADR-MEM-05 D5; memory is
  still quoted data and never part of the system prompt.
- Before a compaction step reads history, memory payloads and memory tool results are replaced by reference
  stubs, so no summary contains memory text and an erased memory cannot survive in one.
- The standing layer and the cards are refreshed at each attempt and each compaction boundary, and nowhere else.
- Child runs get no hook injection; engines get the standing layer only.
- Cost is measured per model call times calls per run, cached and uncached.

### E19. The memory tools are one toolset, loaded on demand

Decision: `memory_search`, `memory_read`, `memory_query` and `memory_write` form one `ToolsetGroup` with
`on_demand`, cues and hints. This replaces E11's hint and E12's always-present definitions.

Invariants:

- A request that needs no memory carries one line for the group and no memory schema.
- The group is preloaded when a cue matches or when a hook served a card or a non-empty index.
- A direct call, a call through tool discovery and a call through the Tool Gateway run the same gate and write
  the same audit event.
- An evaluation arm uses the product's disclosure mode; anything else is a labelled variant.

### E20. Tiers computed by code; promotion on what the person repeats, never on what was served

Decision: four tiers. T0 is the standing layer. T1 is a bounded active set of claim ids per scope, held in the
authority. T2 is the index. T3 is the transcripts.

Invariants:

- Activation is a pure function of the person's own statements: kind, the number of distinct conversations that
  restate it, and how recently. Serve counts are never an input.
- A preference or instruction restated in at least three conversations becomes one kept-memory proposal whose
  text is a verbatim span of the person's message, through settlement and review. A negation cancels it.
- Demotion removes an item from a tier, never from the record. ADR-MEM-05's "decay: not doing" is reworded as "no
  deletion or down-weighting of the record by age".
- T0 and T1 are served from the authority within the hook's deadline when the index is down; only T2 is then
  incomplete.
- The active set stays in the default build only if its ablation clears its bar.

Rejected: promotion by access count (memory reading itself, and whatever was served first wins); model-written
consolidation now (E2's rule stands).

### E21. People can create, hide and correct; agents ask

Decision: a hiding or a correction is the person's own decision and is stored as one, keyed by the part and span
it concerns. One write tool, `memory_write` with `remember`, `correct` and `forget`, replaces `remember` and
`forget_memory`.

Invariants:

- `remember` proposes, as today. `correct` and `forget` always ask the person (ADR-MEM-04), on any item the run
  was served.
- A decision survives a change of extractor and a re-reading of the message, and is erased with what it concerns.
- A person can add a memory directly and can hide or correct any claim on the Memories page.
- Who may write is decided by scope at the authority. An agent never writes a shared scope; it proposes.

### E22. Exact text search has a contract, and memory points at the knowledge graph without adding to it

Decision: grep mode uses RE2 syntax, line by line over the rendered tree, with candidates from an exact n-gram
field that memory owns in its collection. A memory item may hold a private `ABOUT` edge to an existing entity or
record.

Invariants:

- Grep answers "none" only when its candidate set is provably complete; a pattern too broad to check is
  incomplete, never empty.
- Coding engines reach memory through the command line they already have, live and gated. No tree is copied
  into a sandbox.
- An `ABOUT` edge lives in memory's own collections, creates no node anyone else can see, and is followed only
  by the serve gate, which re-checks that the reader can still see the target. Search and query accept an
  `about` filter.
- The graph collections and this edge are built with claims; this amends E3's order.

### Evaluation rules added to E15

- A reported memory score comes only from an arm that ingests histories through the product's write path before
  any question exists and answers through the product's read path. Full context and raw retrieval are baselines.
- No arm reads gold evidence, answer-session ids or question types. An equal-recall comparison is a scoring
  analysis on development data, never a system.
- The first-party path (the person's own conversations, hooks, tiers, budgets, on-demand tools, scope chain) is
  the headline arm and has its own gate; a sentence about imported history says "imported history".
- The context budgets, the tool disclosure mode and the scope chain are pinned in the pre-registration.

### Tests added

Scope: no hook payload outside the run's chain; scoped "current" values; membership removal ends serving on the
next call; no index or graph call without a scope; the agent boundary. Context: pasted text is never the person's
claim; a contextual claim is never injected; precedence against a record; run taint. Budget: bounds at four
window sizes; own sizing with a cursor; a compaction summary holds only stubs after an erasure; the standing
layer is cached after the first call. Tools: one line when memory is not needed; a late need reaches the tool
with the same gate and audit. Tiers: one proposal after the third restatement; tiers served with the index down.
Decisions: a correction and a hiding survive a generation switch; every operation by scope and actor on both
document stores. Search: grep equals `grep -rE` over the export or is incomplete; an `about` filter returns
nothing after the target is revoked. Each has a negative control that must fail.

## One-way doors

- Conversation text in vector stores and at the embedding provider.
- The scope key in every identity key (E16): content keys, claim ids, the vector partition, graph filters and
  the reference index.
- The part-version and content-key scheme: citations and journals reference these ids.
- The claim schema and the attribute registry's keys.
- New graph collections on three stores.
- Published numbers and their method.
- The import route: limited to the person's own data and audited, or it forges history.

## Open, and not verified

- Nothing here was run except the power computations. The external figures above are as their sources report
  them; the reference-set and label-snowball figures come from review models with invented rates.
- Whether a fork preserves original timestamps, so that content keys match.
- Whether the worker's label facts are enough to split memory facts from the own-work label with no other change.
- Whether stored harness answers carry enough provenance for backfill.
- Write timeouts per vector store, the cost of listing entries by owner at a million entries, and of listing
  distinct owners; index set-up for the new graph collections on each store.
- How the kernel rebuilds model context on resume, and whether model-call traces and backups can carry references.
- The cost of the gate's batched read, and of rewriting many reference sets when a widely referenced holder is
  erased.
- Where the person's time zone comes from today.
- Whether ArangoDB can ensure a collection outside `CollectionNames`; if not, a small generic list of module-owned
  collections is added beside it.
- Added on 2026-12-14: who may author agents that others use; whether the flow guard counts a memory read as a
  private read; whether a compaction step sees tool results verbatim; whether cue-based preloading works for
  durable runs; whether the composer can mark pasted ranges; the size of an exact n-gram field on each vector
  store; the power of the pollution and first-party gates.
- BEAM's judge and rubrics, and whether any open leader can be re-run within the spend ceiling. No target rests
  on a guess about them.

## Sources

Benchmarks and datasets (licences as their repository or dataset card states them):

- LongMemEval, "Benchmarking Chat Assistants on Long-Term Interactive Memory" (ICLR 2025):
  https://arxiv.org/html/2410.10813v2; data and code, MIT: https://github.com/xiaowu0162/LongMemEval
- BEAM, "Beyond a Million Tokens: Benchmarking and Enhancing Long-Term Memory in LLMs" (preprint):
  https://arxiv.org/html/2510.27246v1; dataset card, CC BY-SA 4.0: https://huggingface.co/datasets/Mohammadta/BEAM
- MemoryAgentBench, "Evaluating Memory in LLM Agents via Incremental Multi-Turn Interactions" (ICLR 2026):
  https://arxiv.org/html/2507.05257v3; code, MIT: https://github.com/HUST-AI-HYZ/MemoryAgentBench
- LoCoMo, CC BY-NC 4.0: https://github.com/snap-research/locomo

Analyses and systems (all preprints, figures as reported by their authors, not re-run):

- Raw-RAG, "Is Complex Agentic Memory Always Needed? Naive RAG Is Stronger Than We Thought":
  https://arxiv.org/abs/2610.30755
- "Do Conversational Agents Need Explicit Memory? A Controlled Comparison with Raw-History Retrieval":
  https://arxiv.org/html/2610.24671
- "Beyond the Context Window: A Cost-Performance Analysis of Fact-Based Memory vs. Long-Context LLMs for
  Persistent Agents": https://arxiv.org/html/2603.04814
- Chronos, "Temporal-Aware Conversational Agents with Structured Event Retrieval for Long-Term Memory":
  https://arxiv.org/html/2603.16862v1
- Archivist, "Auditable Long-Term Memory: A Deterministic Retrieval Chain Measured at 479/475 of 500 on
  LongMemEval-S": https://arxiv.org/html/2609.38021v1
- TallyMem, "When Agent Memory Needs to Compute: Evidence Access and Executable Aggregation":
  https://arxiv.org/html/2610.19474
- "Bookkeeping, Composition, or Unreachable Gold? Reading MemoryAgentBench's Conflict-Resolution Scores Against a
  Frozen Last-Write Resolver": https://arxiv.org/abs/2610.09193
- "Delivered, Not Used: Evaluating Agent Memory at Its Point of Use": https://arxiv.org/abs/2611.01718
- "Does Memory Need Graphs? A Unified Framework and Empirical Analysis for Long-Term Dialog Memory":
  https://arxiv.org/html/2601.01280v2

Earlier decisions: [ADR-MEM-01](./ADR-MEM-01-memory-settlement-reads-integrity.md),
[ADR-MEM-02](./ADR-MEM-02-lasting-facts-said-in-passing.md),
[ADR-MEM-03](./ADR-MEM-03-recall-what-the-request-needs.md),
[ADR-MEM-04](./ADR-MEM-04-forget-asks-the-person.md),
[ADR-MEM-05](./ADR-MEM-05-memory-that-holds-up-at-scale.md).

Where the evidence is weak:

- Every public memory benchmark is single-user dialogue. The enterprise suite is ours, and so are its numbers.
- The top LongMemEval-S results are author-reported. Archivist's paper says its components were developed on the
  same 500 questions with no held-out set, and its retrieval sources are not released. Chronos's 478 is the count
  Archivist's paper gives for Chronos's 95.60%.
- "Write, access and use loss" is this ADR's framing. The cited papers each isolate one or two of the stages; none
  defines all three.
- The counting evidence comes from agent trajectories, not dialogue, and its high-load bucket is small.
- The graph result holds in one of that paper's two value settings and reverses in the other.
- The reading-format gain was measured on GPT-4o; it may be nothing for a stronger reader, which is why notes
  before the answer are an ablation.
- The fact-only comparison (49.00 against 82.40) does not name the LongMemEval variant it ran.
