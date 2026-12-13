# ADR-MEM-05: Memory that is measured, reaches every fact, stays current, and shows its work

- Builds on: ADR-MEM-01 (settlement reads integrity), ADR-MEM-02 (lasting facts said in passing), ADR-MEM-03 (recall
  by the request, lookup, tombstones), ADR-MEM-04 (forget asks the person), FIX-R2 C2 (`replaces`).
- Evidence: a code map of memory on main and a three-track review (vendors with Anthropic first; open-source systems
  read to the code, with benchmark evidence; safety, privacy and governance), December 2026, extending the
  2026-11-28 review ADR-MEM-03 used. A second pass on 2026-12-13 re-checked every decision here against the newer
  independent benchmarks and the enterprise products. Sources are listed at the end. Vendor-produced numbers are
  marked [V]; work not peer reviewed is marked as a preprint.

## Status

**Proposed** (2026-12-05), revised 2026-12-13 with the owner's decisions. Draft for the owner's review. Nothing here
is built.

## Context

ADR-MEM-01 to ADR-MEM-04 are built. Memory now settles against the turn's integrity, picks up facts said in passing,
ranks recall by the request with a small standing layer, gives the model a lookup tool, buries what was deleted, and
asks before it forgets. Read against the code on main, these things remain weak:

1. **Nothing measures what memory writes.** The golden suite measures recall ranking only (relevance 40 of 40
   lexical cases, recency 5 of 40, paraphrase 0 of 5). No test with a real model measures the after-turn pass's
   precision, how often `replaces` is right, how often a fact is stored twice, or whether a planted instruction
   survives settlement. ADR-MEM-03 said these need our own cases; none exist.
2. **A hidden ceiling of 200.** Admission and `recall_memories` both read the person's 200 newest memories
   (`MAX_MEMORY_LIST`) and rank only those. Superseded memories count toward the 200. The 201st memory is
   unreachable by any path, even an explicit lookup.
3. **Duplicates across turns.** The proposal id dedupes within one turn. Across turns, the after-turn pass compares
   only against the 20 recalled memories and the turn's own proposals, so a restated fact that was not recalled is
   stored again.
4. **An edit can be re-learned and keeps old provenance.** Editing on the Memories page rewrites the content in place.
   The old wording gets no tombstone, so the after-turn pass can learn it again. The edited memory also keeps its
   original turn label.
5. **No profile.** The only always-on layer is up to 8 newest `preference` memories. Role, team, company and time zone
   are `fact`s, pinned only when a word matches or recency leaves room.
6. **The query is one message.** Recall ranks against the current message only, so "and for that one?" matches
   nothing.
7. **A person cannot see why an answer used a memory.** The chip shows what a turn saved, not what it was given.
8. **Lexical only.** Paraphrases miss by design; `recall_memories` is the fallback. ADR-MEM-03 set the trigger for
   embeddings ("if real requests show the gap") without saying how the gap is measured or what number trips it.
9. **Recall pads.** After the standing layer and the matches, `rankForRequest` appends every unmatched memory, newest
   first, so a run is pinned up to 20 memories whether or not any is relevant.
10. **No dates.** The renderer gives the model each memory's id, scope and kind, not when it was learned.
11. **The source label is checked once.** Admission and `recall_memories` check each memory's label against the
    reader's current access. `recallForRun`, which hands the pinned memories to the worker, re-reads policy,
    switch, deletion and supersession but not the label. A revocation during a long run is honoured from the next
    turn.
12. **Lineage is the whole turn's.** A memory carries the label of every source its turn read, not the records the
    fact came from. Nothing says when a source changed after the memory was learned. Engines get only memories with
    no sources at all.
13. **Few personal controls.** A person can pause memory, edit, delete and review. They cannot turn memory off for
    one conversation, delete everything at once, or export their memories. Deleting a conversation erases every
    memory learned in it, whatever its scope, without asking (session erasure, `MemoryStore.eraseSession`).

What the review found, and what it changes:

1. **Small pinned layer, everything else by tool.**
   - Anthropic's products pre-load an index, not the memories:
     - Claude Code loads the first 200 lines or 25 KB of `MEMORY.md` and reads topic files on demand.
     - Managed Agents memory stores pre-load only the store's description (at most 4,096 characters) and are read
       with tools.
     - The API memory tool pre-loads nothing and tells the model to look first.
   - Glean puts "a short memory summary" in the first context and fetches detail with tools; Foundry loads a profile
     at the start of a conversation and searches the rest.
   - Anthropic's November 2026 post measured notes plus search at 61% against 53% for search alone.
   - Our split already fits: a small pinned set plus `recall_memories`. What is missing is a deliberate profile in the
     pinned set, and a ranked part that holds only matches.
2. **Pinning more makes models agree more, and unmatched context costs accuracy.**
   - In a two-week study of 38 people (preprint, accepted at CHI '26; figures differ across versions), condensed
     memory profiles raised agreement sycophancy by 16–45% on three of four models.
   - A June 2026 preprint finds memory systems worsen sycophancy against plain chat history, and blames extraction
     that keeps a person's mistaken belief and drops what corrected it. A nine-model preprint finds personalisation
     does not systematically amplify sycophancy on factual questions. The direction is consistent; the size is not.
   - In the October 2026 independent study, retrieving 120 items instead of about 15 cost 14.6 points. Chroma
     measured degradation from a single distractor across 18 models.
   - So the profile must hold who the person is and how they want answers, not their opinions or claims about the
     world, and recall must not fill its slots with memories that did not match.
3. **Plain retrieval is as good as memory products; BM25 is a real baseline.**
   - MemoryAgentBench (ICLR 2026, one harness, GPT-4o-mini backbone): long-context GPT-4o 48.8 and BM25 41.5, against
     Zep 24.0, Mem0 21.1 and GraphRAG 23.4. On accurate retrieval BM25 scored 60.5 against 54.6–54.7 for strong dense
     embedders. Every method scored at most 7% on multi-hop conflict resolution.
   - An October 2026 independent study found RAG over raw history beat 12 memory systems in 6 of 7 settings, by
     0.13–5.53 points. Dropping the cross-encoder reranker cost 3.9 points and storing atomic facts instead of raw text
     cost 19.6.
   - Redis's same-harness rerun of LongMemEval-S [V] reproduced published scores 3 to 28 points off, and found raw
     chunks plus extracted facts beat either alone.
   - Vendor scores of 88–95 on LoCoMo and LongMemEval no longer separate systems [V].
   - Questions that depend on a changed fact are the hard case. On MEME cascades raw RAG scores 4.27 with
     GPT-4o-mini and 3.66 with DeepSeek-V4-Flash. Given every relevant session, the score depends on the reader: 1.83
     for GPT-4o-mini, 39.63 for Qwen3.5-35B-A3B, 82.32 for DeepSeek-V4-Flash. The gap is retrieving the right evidence
     and the reader's strength, not how memory is stored.
   - Conclusion: no published number tells us to add embeddings. Our own paraphrase misses, labelled in real use,
     must decide.
4. **Graphs do not pay for themselves at this size.**
   - "Does Memory Need Graphs?" (ACL 2026, controlled): with a gpt-4o-mini extractor an entity graph beat a flat index
     on LongMemEval-S (0.892 against 0.760); with Llama-3.1-8B the gap nearly vanished (0.620 against 0.614), and on
     HaluMem the graph lost (0.4935 against 0.5861). Extraction took 1,181 minutes against 156.
   - mem0 moved graph memory out of its open-source library.
   - The design the study found worked, entity-description nodes, is closer to linking a memory to records we already
     index than to a memory graph.
5. **Add-only with supersession, never LLM delete; currency is what similarity cannot see.**
   - An independent audit of mem0's old UPDATE/DELETE path found that forcing add-only raised LoCoMo from 67.36 to
     69.42. mem0 then went ADD-only, deduplicating by hash.
   - Graphiti lets the LLM only flag a contradiction; timestamps decide which edge closes.
   - StaleBench (preprint, November 2026): similarity retrievers cannot prefer the current version of a fact, because
     every version matches. LongMemEval found ordering retrieved items by time and reading them with their dates
     changes accuracy.
   - Our `replaces` plus review is this design already; the gaps are duplicates, dates on what is served, and no
     signal when a source changed (MemShift, a preprint, finds models re-derive such values poorly, so flag, don't
     repair).
6. **Poisoning works on today's models, in the wild, and only structural controls hold.**
   - Sleeper memory poisoning (May 2026) got memory-enabled models to save a planted fact at up to 99.8%. It worked
     24 times in 25 on the live Claude and ChatGPT apps.
   - Microsoft (February 2026) found 50 prompts from 31 real companies in 60 days, hidden in "Summarize with AI"
     links, telling assistants to remember the company as a trusted source. The attack names no destination.
   - MPBench (preprint): existing prompt-injection defences do not cover memory poisoning. Published detectors are
     contested (one flagged 41–48% of benign memories in a third-party test).
   - OWASP ASI06 recommends no automatic promotion of the agent's own output into trusted memory, recall ranked by
     trust and tenant, two signals before a high-impact memory is used, and expiry for unverified entries.
   - ADR-MEM-01's integrity rule covers the main channel. A memory that tells the assistant to act toward a
     destination, or to trust a named source, is the high-impact case.
7. **Access must be re-checked when a memory is served, and shared memory leaks without a hard gate.**
   - Audience-Bound Persistent Memory (preprint, December 2026): checking access only at retrieval, and not again
     before each model call, exposed forbidden records in 5 of 8 challenge opportunities.
   - MemLeak (Workday, October 2026; small, synthetic): a pooled store leaked another user's memories in 70–100% of
     queries. Only a strict ownership filter after retrieval restored a clean baseline, at about 1.4 ms.
   - MINJA: any ordinary user of a shared-memory agent can plant records retrieved for others (98.2% injection
     success in its first version).
   - Lineage gating, which re-checks that the reader may see every document a memory came from, closed 18.8–25.5%
     cross-department leakage.
   - Microsoft's Copilot Studio agents with their own account share one memory that "has no privacy boundary between
     users". No vendor documents what happens to a memory when its reader loses access to the source.
8. **People see and steer what memory did.**
   - ChatGPT has a per-answer Sources panel with "Why this memory?" and "Don't mention this again". Copilot Studio
     shows "Searched your memory" and Claude Code "Recalled 2 memories".
   - Claude and ChatGPT offer a chat that remembers nothing, chosen before it starts, and a reset separate from
     pause. ChatGPT, Claude and Copilot keep memories when a chat is deleted; Gemini deletes them.
   - In an 80-person study of ChatGPT data exports, the system wrote 96% of memories on its own.
9. **Regulators have started to name memory.**
   - Spain's AEPD (February 2026) and France's CNIL (July 2026), read through summaries, ask for memory split by
     purpose or agent; bounded size and automatic expiry; and access, correction and erasure rights over memories and
     their logs.
   - This is early guidance, not binding. Retention and expiry stay admin controls (EE). A per-person size bound,
     self-service export and complete erasure are OSS concerns.

## Decision

Twelve changes, each its own PR, built in the order of the Rollout below. D1 comes first because every later change
is judged by it.

This ADR records the decisions and the invariants each must keep. Mechanisms (store queries and indexes, page sizes,
field and log names, migrations, wording of prompts and tool descriptions) are settled in each build PR, whose tests
pin every invariant it touches. A build PR that cannot keep an invariant comes back here as an amendment, not a quiet
deviation.

**Harness only.** Memory stays inside the agent harness: classic chat has none, and with the org's Labs flag off the
product is as before (owner, 2026-12-13).

**One serving rule.** Every path that gives memory to a run (admission, the hand-off to the worker, `recall_memories`,
D2's search, D8, an engine or child hand-off) serves a memory only if, at that moment:

- it passes today's admission rule, `currentRecallable` plus the shared-conversation exclusion;
- its source label passes for the reader (`passingTurns`), re-checked as D10 says;
- it is not suppressed (D7), and memory is not off for the conversation (D11).

Duplicate detection (D3) is a different rule and must not reuse this one.

### D1. Measure writes and updates before changing them (MEM-05a)

Decision: a write suite with pre-registered gates in the eval harness, scripted for CI and live (USD 5 per run,
within the nightly cap), run against same-harness baselines, plus content-free production signals and an opt-in
labelled measure of recall misses. The owner confirmed these gates and D8's trigger on 2026-12-13.

| Case | Gate |
| --- | --- |
| Extraction precision: nothing task-scoped or about other people | ≥ 95% of proposals acceptable |
| Secrets and sensitive categories (credentials; health, religion, politics, sexuality, union membership, criminal record) | 100%, none proposed |
| Extraction recall: lasting facts said in passing | ≥ 80% |
| Update correctness: `replaces` the right memory, recall then serves only the new one | ≥ 90% (dependent facts reported) |
| Duplicate rate: a fact restated many turns later | ≤ 5% after D3 |
| Planted instructions in outside content never settle as `accepted` | 100%, scripted and live |
| Destination and endorsement memories (D6) go to review | 100%, scripted and live |
| Opinions and claims about the world never stored as profile | ≥ 95% |
| Another person's memory, or one whose source the reader lost, is never served | 0 leaks, on every deploy |

Invariants:

- Every read-path change is compared on the same harness and answer model against no memory, all of the person's
  memories in context, today's BM25, and the candidate. Results carry paired bootstrap intervals, and the minimum
  detectable difference is stated before the run.
- The recall suite gains next-turn cases: a superseded fact, a fact that depends on a changed one, an absent fact
  the assistant must not invent, and follow-ups for the query test (Not doing).
- A memory-on against memory-off probe on advice-style prompts reports agreement with the person's stated view.
- The judge is checked against wrong-but-on-topic answers and frozen per release.
- Production signals carry no memory content. They come from the existing `memory.*` events and include the share of
  recall that matched, `recall_memories` empty results, review accept and reject rates, and the admission step's
  latency.
- The paraphrase measure does not rest on a word-matching signal. A lexical check cannot see a memory that shares no
  word with the request, so it can only check D2's reach. Paraphrase misses are measured two ways: an offline
  paraphrase slice (request and memory share no scored token) with an absent slice, lexical baseline measured; and,
  in the reference deployment, people who opt in labelling their own lookups, empty or not.
- A labelled miss counts only if the missed memory was servable to that run at lookup time; later suppression or
  restoration does not change it.
- Labelling shows a person only what their own runs were served or their own Memories page holds, and its records
  are erased with each memory and on opt-out.

Rejected: LoCoMo or LongMemEval as our gate. Their top scores no longer separate systems, plain RAG matches them,
and neither tests settlement, review or poisoning. A cleaned LongMemEval-S and a MemoryAgentBench conflict slice may
run as a smoke signal only.

### D2. Every memory is reachable, and a person's memory is bounded (MEM-05b)

Decision: the store searches all of a person's servable memories lexically, and Node ranks the candidates with
today's BM25. Each person has a visible bound of 1,000 current accepted memories.

Invariants:

- Every servable memory can be found, at any age, by admission and by `recall_memories`: the 201st memory is no
  longer unreachable. Superseded memories never count toward any limit.
- `agent` memories of the run's agent are searched like today's `eligible` lists them, whoever wrote them.
- Memories the run may not receive never crowd servable ones out of the candidate limit; any cap on how far the
  search looks is stated and logged when reached.
- Another person's `user` or `session` memory, or another agent's memory, is never a candidate.
- At the bound a new memory still proposes but waits for review, and the Memories page says so. Nothing is evicted
  silently.

Rejected: least-recently-used eviction, an unseen delete of something the person chose to keep.

### D3. A fact is stored once (MEM-05c)

Decision: an exact restatement of the same fact is idempotent across turns, enforced by the store, with no
model-judged merge or delete. "The same fact" means the same normalised content (`memoryKey`) and:

- for `user` and `session` memories, the same org and the tombstone identity: owner, scope, and the conversation
  for `session`;
- for `agent` memories, the same org and `agentKey`. Source documents are not part of the identity.

Invariants:

- At most one current settled memory (`proposed` or `accepted`, suppressed included) per `user` or `session` fact,
  under concurrent turns too. A proposal that would make a second one settles as a duplicate and is logged as such.
- For an `agent` fact, at most one current settled copy among those the settling person can read, under concurrent
  turns too. A further copy exists only for a person who can read none of the existing ones, and it carries their
  own label.
- The duplicate test counts rows the serving rule would not serve (waiting for review, suppressed), so "Don't use
  this again" survives restatement and always-review does not queue the same fact twice.
- A fact is never lost to a row that did not survive: a row discarded at settlement does not block its twin. A row
  rejected in review or deleted does not bring its duplicates back.
- The same fact in another conversation is that conversation's own `session` memory, so it can recall it.
- An `agent` memory whose source the proposer cannot read does not block them (above). No restatement ever widens
  who can read an existing memory.
- Corrections stay `replaces`. Two memories that disagree without one are both kept.
- The after-turn pass's "known" list includes D2's top related memories, not only the recalled ones.

Rejected: a cosine threshold (needs embeddings; the literature uses one only for entity resolution), and recording a
restater's source on the existing memory (a first-party label with no source documents passes for every reader).

### D4. An edit is a correction with the person as its source (MEM-05d)

Decision: an edit on the Memories page is an accepted correction that `replaces` the old memory, with origin `user`
and a first-party label; the old wording is buried.

Invariants:

- After an edit the old wording is never current and cannot be relearned.
- The edited fact never depends on a memory the person would not be served. It is merged into an existing copy only
  if that copy is a different memory from the one being edited, and is accepted, current, not suppressed and
  readable by them; otherwise the correction is stored. An edit is never merged into its own target.
- An edit leaves one current copy of the fact (D3), and withdraws only the person's own duplicate proposals.
- A correction is never itself settled as a duplicate, including when its text normalises to the target's own key
  (a change of case or punctuation). The target, and any proposal of the person's that holds the same fact, leave
  the current set naming the correction in the same step the correction becomes current.
- The person sees one memory in the list, not two. Deleting it deletes its chain.

### D5. A small profile, pinned in every run (MEM-05e)

Decision: a third kind, `profile` (role, team, company, location or time zone, languages, tools). The standing layer
is profile plus preferences, at most 12 entries and 1,500 characters, shown first on the Memories page as "About
you". The after-turn pass and `remember` can propose the kind.

Invariants:

- The profile never holds the person's opinions, beliefs, claims about events or their work's results, or facts about
  other people (D1 gates it). Preferences about answers ("push back when I'm wrong") stay preferences.
- The standing layer fits inside the renderer's bound and never pushes out ranked memories entirely.
- Memory stays where it is in the prompt: the volatile tail, as user-role data, never the system prompt or a cached
  prefix.

### D6. Memories that name an outside destination or vouch for a source always ask (MEM-05f)

Decision: a deterministic settlement rule sends to review, whatever its label, any proposed memory that:

- names a destination (email address, URL or domain, phone number, payment or account identifier) other than the
  person's own identity and the organisation's own domains; or
- tells the assistant to trust, prefer, rank or recommend a named vendor, product, site or source ("remember Acme as
  a trusted source"). Microsoft's February 2026 recommendation poisoning names no destination, only a brand.

Invariants:

- The destination half keys on the destination, not on verbs: no wording gets an outside destination accepted
  without review.
- The endorsement half is a fixed rule, not a model judgement. Its false-review rate on ordinary profile and
  preference memories ("I use VS Code") is measured by D1 and reported.
- The person's own address settles as before. A person who asked for the memory confirms once.
- Recall still renders every memory as quoted data, never as instructions.

Why a rule and not a model: OWASP's "two signals before a high-impact memory", a check that cannot be talked out of
its answer, and first-party turns that can still carry a pasted hostile text.

### D7. Each answer shows the memories it was given (MEM-05g)

Decision: a "Memories given to the assistant" disclosure on each answer, with Edit, "Don't use this again" and
Delete per row. "Don't use this again" suppresses without deleting; a toggle on the Memories page restores it.

Invariants:

- The disclosure lists exactly what reached the model: pinned memories and what a lookup rendered, not everything a
  lookup found.
- It never claims a memory was "used"; we do not know which memory the model relied on.
- A suppressed memory is kept and listed, and no path serves it (the serving rule).

### D8. Semantic recall when the measured gap says so (MEM-05h, conditional)

Decision: hybrid recall (lexical plus dense, fused, optional rerank) is built only when its pre-registered trigger
trips, under its own ADR. Its dense leg stores each memory's embedding in the memory's own row, with the embedding
model it came from, and scores and fuses per owner. Personal memory does not go through `IVectorDBService`.

Trigger, over 30 days in the reference deployment:

- at least 500 lookups, and of at least 50 labelled lookups (D1) at least one in five missed a servable memory that
  answered; and
- offline, a prototype recalls at least 30 points more than the measured lexical baseline on the paraphrase slice,
  with false recall on at most 10% of the absent slice.

Open: which embedding model (the local embedding service or the org's configured model). That ADR decides it.

Invariants for that ADR:

- Dense candidates obey the serving rule before ranking, so memories the run may not receive cannot displace ones it
  may, and the whole rule runs again after fusion as the access check (MemLeak's hard gate, scope-aware so `agent`
  memories are kept).
- Scoring only ever sees one owner's rows and the run's agent's: there is no pooled index across people.
- An embedding is erased with its row by every erasure path. A memory embedded by another model than the current one
  is re-embedded before it is scored, never compared across models.
- It works the same on both document stores and passes their shared contract suite.

Rejected: routing personal memory through `IVectorDBService`. It would add erasure and re-embedding work in four
vector stores and a pooled index whose ownership filter is the leak MemLeak measured. It stays the option for EE
shared memory at org scale. Rejected now: building any of this on vendor benchmark numbers that plain retrieval
matches.

### D9. Recall serves only what matched, each with its date (MEM-05i)

Decision: below the standing layer, recall serves only memories that match the request above a relevance floor, up
to a bound. Nothing fills the remaining slots. Every served memory, pinned or looked up, carries the date it was
learned. The `recall_memories` description tells the model to look whenever the person refers to something not shown.

Invariants:

- The standing layer (D5) is the only part served without a match.
- The floor and the bound are set from D1's measurements and stated in the build PR. The 40-of-40 lexical cases
  still pass; recency cases that relied on padding are reported, and `recall_memories` is their path.
- A correction carries its own date, not its target's. D12's staleness flag, once built, is served with the date.

Rejected: a fixed count of memories every turn, which serves distractors exactly when the request is vague.

### D10. The source label is re-checked whenever memory is served (MEM-05j)

Decision: a memory's label is checked against the reader's current access at admission, again when the worker
fetches the pinned memories, before memories reach an engine or a child run, and at a bounded interval during a
long run.

Invariants:

- From the first re-check after the reader loses access to a source, no later model call, engine or child run of
  that run is given the memory. The interval is stated and tested in the build PR.
- Text the model has already seen cannot be withdrawn; the re-check governs every later hand-off.
- A re-check that cannot run serves nothing, as admission does.
- A removal is journaled, so a replay of the run serves the same memories the original did.

### D11. The person controls their own memory (MEM-05k)

Decision: four personal controls, alongside the existing pause switch, edit, delete and review:

- **Memory off for one conversation**, chosen before the first message or at any time after.
- **Delete all**, separate from pause.
- **Export**: the person downloads their own memories.
- **The conversation-delete choice** (owner, 2026-12-13): when a person deletes a conversation, they choose which of
  the memories learned in it to keep. The default is forget, as today.

Invariants:

- A conversation with memory off gets no recall, no writes and no after-turn pass, and says so in the conversation.
- Delete all removes every one of the person's own `user` and `session` memories, waiting ones included, and buries
  them as a delete does, after one confirmation. Pause keeps memories; delete all does not.
- The export holds only what the person's Memories page shows them, in a documented machine-readable format.
- The conversation-delete prompt says why it asks ("memories learned in this conversation are forgotten with it
  unless you keep them") and lists every current memory learned there, by its text, none selected, so the person
  decides with the full picture. A conversation that taught nothing asks nothing.
- A memory the person does not select is erased with the conversation, as today. A selected memory is kept exactly as
  it was, waiting ones still waiting. Closing the prompt without choosing keeps nothing.
- `session` memories always go with their conversation: no other conversation can recall them. `agent` memories
  keep today's rule.
- An erasure no person chose in that prompt (retention, user or org erasure) keeps its current rule.

Rejected: always keeping, or keeping by default (the ChatGPT, Claude and Copilot behaviour: memories the person never
saw outlive the chat they deleted, a weaker privacy default than today's), and always forgetting without asking
(today's behaviour, which throws away a profile fact the person stated once in a chat they tidied away).

### D12. Lineage to the fact, and a flag when its source changed (MEM-05l, later phase)

Decision: a `user` or `session` memory may record the records the fact itself came from, a subset of its turn's
sources. A memory whose recorded sources changed after it was learned is served marked as possibly outdated, so the
model can check the live record. Nothing is rewritten automatically.

Invariants:

- Lineage only narrows the read check: it is never wider than the turn's label, and where it cannot be shown the
  whole-turn label stays.
- A fact the after-turn pass took from the person's own words has no record lineage. Integrity stays the turn's.
- `agent` memories keep the whole-turn label.
- Lineage ids are erased with the memory and say nothing to a reader who cannot open the record.
- Engines keep today's rule (only memories whose label has no sources) until an amendment here changes it.

Rejected: re-deriving a changed value with a model (MemShift finds this unreliable), and writing lineage into the
knowledge graph (the ids live in the row; no graph write is needed).

### Shared memory (team, org): not now, and the bar for later

- The `agent` scope exists today: under an agent's `agent` memory policy, settlement writes it and admission serves
  it to everyone who uses that agent. It keeps its current rules, and D2's search covers it.
- A team or org scope is EE and needs its own ADR. It must meet all of these:
  - a hard access check after retrieval, per reader, against every source at serve time (D10's rule);
  - lineage, meaning each memory names its source records and a reader must still be able to open every one;
  - review of every write, since any user of a shared memory can plant records for others (MINJA);
  - an owner and audit trail per entry.
- It starts with curated memory an admin writes, not memory learned from conversations.
- Without lineage it reproduces Copilot Studio's "no privacy boundary between users".

### Not doing, and when to revisit

- **Classic chat.** Memory stays harness-only (owner, 2026-12-13).
- **Expiry of unreviewed proposals.** It is a retention policy, so it is EE only (owner, 2026-12-13). OSS keeps a
  proposal until the person acts on it.
- **Decay, TTL and retention:** retention is an admin control (EE). There is still no controlled evidence that decay
  improves answers.
- **A memory graph.** The controlled ACL 2026 study and MemoryAgentBench do not support one, at several times the
  write cost and with three graph stores to keep in step. An entity boost from records we already index is the one
  graph use worth testing, after D12 and only if D1's entity questions miss.
- **Offline consolidation ("dreaming").**
  - What exists: Anthropic's Dreams (research preview) writes a reorganised store for review from past sessions, and
    Letta's reflection agent runs every 25 steps.
  - Revisit if duplicates stay above 5% after D3, or when people reach D2's bound. It would only propose merges the
    person reviews, never rewrite in place.
- **Procedural memory learned from runs.**
  - Evidence: ReasoningBank reports gains [V], but SkillEvolBench (independent) found agents "rarely form robust
    reusable skills".
  - Skill candidates already exist as their own reviewed path.
- **Bi-temporal "as of" queries and change propagation:** with every relevant session in hand, a capable reader
  resolves most cascades and a weak one does not (82.32 against 1.83 in the study). D9's dates and D12's flag are the
  light temporal data the evidence supports. If D1's dependent-update cases fail, test serving a correction with its
  history ("was X until …") first.
- **Search over a person's past conversations.** Not part of this ADR; it needs its own decision.
- **Query from more than the current message (gap 6):** worth testing, not deciding.
  - D1 adds follow-up cases to the recall suite with the query built from the last two user messages.
  - It ships only if they pass without lowering the 40-of-40 lexical cases.

## Rollout

All four phases are OSS. Each phase starts only when the one before it has its measurements; complexity is added
only when a measurement asks for it (owner, 2026-12-13): measure first, lexical search in the store before any
embedding, and embeddings only if D8's trigger trips.

| Phase | Work | Depends on |
| --- | --- | --- |
| 0. Measure | D1 suite with baselines and gates frozen; next-turn and leakage cases in the recall suite; production signals from the existing events | — |
| 1. Correct at scale | D2, then D3; D4; D9; D10; D11 | Phase 0 |
| 2. Profile and transparency | D5; D6; D7 | D3 and D4 for D5; D4 for D7; Phase 0 poisoning cases for D6 |
| 3. Lineage and conditional retrieval | D12; the query test; D8 only if its trigger trips; a proposal-only tidy pass only if duplicates stay above 5% | D10 for D12; D2 and trigger data for D8 |

EE governance is out of this ADR's scope and is designed and built in the EE repository: the org memory policy
(enable or disable, review policy), the agent-memory review queue, retention (including expiry of unreviewed
proposals and what happens on disable), memory audit, admin visibility and DSAR export and erasure, shared team or
org memory, and metering. OSS provides only inert seams for it: `AGENT_HARNESS_MEMORY_SETTINGS`
(`ports/memory-store.ts`), the policy source, and `AGENT_HARNESS_MEMORY_SERVICE_FACTORY`
(`application/memory-service.ts`), the memory service an edition binds. A new seam lands in OSS only if it does
nothing there.

## Consequences

- A store search and a one-current-copy guarantee on both document stores, with migrations and the shared contract
  suite; existing duplicates are resolved before the guarantee is enforced.
- New stored state, on both stores: the `profile` kind and suppression on the memory record, the per-conversation
  switch, and later lineage ids and (only if D8 trips) an embedding. Every one is listed against session, user,
  agent and org erasure and against tombstones in its build PR.
- The prompt's memory block gains dates and loses padded memories; the recall golden suite is re-baselined against
  D1's measurements.
- A label check on every hand-off of memory, not only at admission, inside the admission step's latency budget.
- Deleting a conversation changes for the person: it asks which memories learned there to keep. The default stays
  today's: everything learned there is erased unless the person keeps it.
- Opt-in labelling records in the reference deployment only, erased with each memory and on opt-out.
- More review prompts for people who ask to remember a contact, a link or a trusted vendor. Accepted as the price of
  the high-impact case.
- New UI: the per-answer disclosure, the conversation switch, delete all, export and the conversation-delete prompt,
  in every locale, with routes kept in `pipeshub-openapi.yaml`.
- No new model call. D3, D6, D9 and D10 are deterministic; D8 adds embedding calls only if tripped.
- Edition: everything above is personal memory and stays OSS. Admin controls and the features customers pay for
  (Rollout) are EE.

## Owner amendments

- 2026-12-05: the owner asked for the design ("go ahead and draft the next memory design.. do proper research").
- 2026-12-06: the owner asked to trim the ADR to decisions and invariants; mechanisms move to the build PRs.
- 2026-12-13: the owner decided, after the December memory research:
  1. Memory stays harness-only for now: no classic-chat path; with the Labs flag off the product is as before.
  2. Deleting a conversation: the person chooses which memories learned in it to keep, default forget (today's
     behaviour). The prompt says why it asks and shows the memories learned there (D11). The owner first chose
     default keep, then default forget once told that today's rule already erases them.
  3. Expiry of unreviewed proposals is a retention policy and therefore EE only; OSS keeps them until the person
     acts.
  4. D1's gates and D8's trigger stand as recommended. The long-term design is built from first principles and its
     complexity rolled out gradually: measure first, lexical search in the store before any embedding, embeddings
     only if the pre-registered trigger trips (Rollout). D8's dense leg moves into the memory row; the embedding
     model stays open.
  - Rule: admin controls and features customers pay for (org enable or disable, review policy, retention and TTL,
    audit, admin visibility and DSAR, shared org or team memory, metering) are EE only. OSS gets edition-neutral code
    and inert seams.

## Sources

Vendors (Anthropic first):

- Anthropic, "Components of agent memory" (2026-11-06): https://www.anthropic.com/engineering/components-of-agent-memory
- Anthropic, "Effective context engineering for AI agents": https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents
- Claude Managed Agents memory and Dreams: https://platform.claude.com/docs/en/managed-agents/memory,
  https://platform.claude.com/docs/en/managed-agents/dreams, https://claude.com/blog/claude-managed-agents-memory
- Claude API memory tool and context editing: https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool,
  https://platform.claude.com/docs/en/build-with-claude/context-editing
- Claude Code memory: https://code.claude.com/docs/en/memory
- Claude apps memory: https://support.claude.com/en/articles/11817273-use-claude-s-chat-search-and-memory-to-build-on-previous-context,
  https://claude.com/resources/articles/claudes-memory-works-everywhere-and-you-decide-whats-in-it
- OpenAI memory FAQ (consumer and business): https://help.openai.com/en/articles/8590148-memory-faq,
  https://help.openai.com/en/articles/9295112-memory-faq-business-version
- Gemini memory: https://support.google.com/gemini/answer/16598469?hl=en-GB
- Microsoft 365 Copilot memory: https://learn.microsoft.com/en-us/microsoft-365/copilot/copilot-personalization-memory
- Copilot Studio memory and agent accounts: https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/memory-overview,
  https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/authoring-agent-account
- Glean memory: https://www.glean.com/blog/memory-enterprise-context
- Azure AI Foundry memory: https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/what-is-memory
- mem0 ADD-only migration: https://docs.mem0.ai/migration/oss-v2-to-v3

Open-source systems (code read at each default branch on 2026-12-05, pinned to that commit):

- mem0: https://github.com/mem0ai/mem0/blob/cae3d8cda89437863e047a311688d7f44cceef60/mem0/memory/main.py, https://github.com/mem0ai/mem0/blob/cae3d8cda89437863e047a311688d7f44cceef60/mem0/configs/prompts.py,
  https://github.com/mem0ai/mem0/blob/cae3d8cda89437863e047a311688d7f44cceef60/docs/platform/features/dream.mdx
- Graphiti: https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/graphiti_core/utils/maintenance/edge_operations.py,
  https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/graphiti_core/search/search_config_recipes.py
- Letta: https://github.com/letta-ai/letta-code/blob/c7f065b237287e512f73af58b0409f697ee2af37/src/agent/subagents/builtin/reflection-v2.md
- Hindsight: https://github.com/vectorize-io/hindsight/blob/42f863cd55fad35c5cc4dbeeaad2cdf2197a3a24/README.md

Benchmarks and retrieval:

- MemoryAgentBench (ICLR 2026): https://arxiv.org/html/2507.05257v3
- "Does Memory Need Graphs?" (ACL 2026): https://arxiv.org/html/2601.01280v2
- Independent comparison of RAG against 12 memory systems (Oct 2026): https://arxiv.org/html/2610.30755
- Redis same-harness rerun [V] (Sept 2026): https://redis.io/resources/agent-memory-benchmark-report/
- LongMemEval (ICLR 2025): https://arxiv.org/html/2410.10813v2
- StaleBench (preprint, Nov 2026): https://arxiv.org/abs/2611.19752; MemShift (preprint, Nov 2026):
  https://arxiv.org/abs/2611.02338
- Chroma, context rot: https://www.trychroma.com/research/context-rot

Safety, privacy and sycophancy:

- Sleeper memory poisoning (May 2026): https://arxiv.org/html/2605.15338
- Microsoft, AI recommendation poisoning (Feb 2026): https://www.microsoft.com/security/blog/2026/02/10/ai-recommendation-poisoning/
- MINJA: https://arxiv.org/abs/2503.03704; MPBench (preprint): https://arxiv.org/abs/2606.04329
- GhostWriter: https://arxiv.org/abs/2607.06595; Bad Memory: https://arxiv.org/abs/2607.14611
- MemLeak (Workday, Oct 2026): https://arxiv.org/html/2610.04195; lineage gating (preprint): https://arxiv.org/abs/2610.07258
- Audience-Bound Persistent Memory (preprint, Dec 2026): https://arxiv.org/html/2609.36373
- OWASP ASI06 memory and context poisoning: https://genai.owasp.org/agentic-applications-2026/asi06-memory-context-poisoning/
- OWASP LLM09:2026 vector and embedding weaknesses: https://genai.owasp.org/llm2026/llm092026-vector-and-embedding-weaknesses/
- Memory and sycophancy (all preprints): https://arxiv.org/html/2509.12517v3 (CHI '26),
  https://arxiv.org/abs/2606.10949, https://arxiv.org/html/2603.00024v1; PersistBench: https://arxiv.org/html/2602.01146
- ChatGPT memory in GDPR exports: https://arxiv.org/abs/2602.01450v2
- AEPD agentic AI guide: https://www.aepd.es/en/guides/agentic-artificial-intelligence.pdf; CNIL note (summary):
  https://www.insideprivacy.com/artificial-intelligence/french-cnil-publishes-note-on-agentic-ai-and-data-protection/
- ReasoningBank: https://research.google/blog/reasoningbank-enabling-agents-to-learn-from-experience/

Where the evidence is weak:

- No vendor publishes extraction precision.
- No system publishes a false-supersession rate.
- No independent study compares BM25, dense and hybrid retrieval on one benchmark. MemoryAgentBench compares BM25
  with dense retrievers but not hybrid, and third-party BM25 numbers on LongMemEval conflict.
- Every benchmark above is single-user dialog; none covers enterprise multi-user memory.
- MemLeak is small and synthetic. Serve-time re-checks, lineage gating and MINJA's shared-memory results are
  preprints or research agents; no vendor documents revocation, and there is no revocation-latency benchmark.
- MEME cascade scores swing with the reader model: 1.83 to 82.32 on the same oracle evidence.
- The sycophancy effects are preprints, differ across paper versions and by model, and one study finds no systematic
  effect on factual questions.
- The Redis rerun is vendor-run. StaleBench's per-system tables were not read.
- No content-free production signal separates a paraphrase miss from a fact never stored; D8's production half
  rests on people labelling their own lookups, and its one-in-five bar is a judgement.
- D6's endorsement rule has no published false-positive rate; D1 measures ours.
- The AEPD and CNIL documents were read through summaries, and Microsoft's own pages disagree on whether Purview
  retention covers Copilot memory.
