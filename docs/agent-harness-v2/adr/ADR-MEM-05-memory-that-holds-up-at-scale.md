# ADR-MEM-05: Memory that is measured, reaches every fact, stays current, and shows its work

- Builds on: ADR-MEM-01 (settlement reads integrity), ADR-MEM-02 (lasting facts said in passing), ADR-MEM-03 (recall
  by the request, lookup, tombstones), ADR-MEM-04 (forget asks the person), FIX-R2 C2 (`replaces`).
- Evidence: a code map of memory on main and a three-track review (vendors with Anthropic first; open-source systems
  read to the code, with benchmark evidence; safety, privacy and governance), all December 2026, extending the
  2026-11-28 review ADR-MEM-03 used. Sources are listed at the end. Vendor-produced numbers are marked [V].

## Status

**Proposed** (2026-12-05), draft for the owner's review. Nothing here is built.

## Context

ADR-MEM-01 to ADR-MEM-04 are built. Memory now settles against the turn's integrity, picks up facts said in passing,
ranks recall by the request with a small standing layer, gives the model a lookup tool, buries what was deleted, and
asks before it forgets. Read against the code on main, eight things remain weak:

1. **Nothing measures what memory writes.** The golden suite measures recall ranking only (relevance 40 of 40
   lexical cases, recency 5 of 40, paraphrase 0 of 5). No test with a real model measures the after-turn pass's
   precision, how often `replaces` is right, how often a fact is stored twice, or whether a planted instruction
   survives settlement. ADR-MEM-03 said these need our own cases; none exist.
2. **A hidden ceiling of 200.** Admission and `recall_memories` both read the person's 200 newest memories
   (`MAX_MEMORY_LIST`) and rank only those. The 201st memory is unreachable by any path, even an explicit lookup.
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

What the review found, and what it changes:

1. **Small pinned layer, everything else by tool.**
   - Anthropic's products pre-load an index, not the memories:
     - Claude Code loads the first 200 lines or 25 KB of `MEMORY.md` and reads topic files on demand.
     - Managed Agents memory stores pre-load only the store's description (at most 4,096 characters) and are read
       with tools.
     - The API memory tool pre-loads nothing and tells the model to look first.
   - Anthropic's November 2026 post measured notes plus search at 61% against 53% for search alone.
   - Our split already fits: a small pinned set plus `recall_memories`. What is missing is a deliberate profile in the
     pinned set.
2. **Pinning more makes models agree more.**
   - CHI '26: condensed memory profiles raised agreement sycophancy by 16–45% on three of four models.
   - Writer reports up to 25× more sycophancy with memory systems. It blames compression that keeps a person's
     mistaken belief and drops what corrected it (reported by The Register; papers not opened).
   - So the profile must hold who the person is and how they want answers. It must not hold their opinions or claims
     about the world.
3. **Plain retrieval is as good as memory products; hybrid plus rerank is the shape that wins.**
   - An October 2026 independent study found RAG over raw history beat 12 memory systems in 6 of 7 settings, by
     0.13–5.53 points.
   - In that study, dropping the cross-encoder reranker cost 3.9 points and storing atomic facts instead of raw text
     cost 19.6. Top-k from 5 to 60 was nearly flat, while 120 cost 14.6.
   - Vendor scores of 88–95 on LoCoMo and LongMemEval no longer separate systems [V].
   - Knowledge-update questions ("X changed to Y") score about 91–92 for raw RAG, so simple updates are close to
     solved.
   - Questions that depend on a changed fact are the hard case. On MEME cascades raw RAG scores 4.27 with
     GPT-4o-mini and 3.66 with DeepSeek-V4-Flash. Given every relevant session (the paper's phase-visible oracle),
     the score depends on the reader: 1.83 for GPT-4o-mini, 39.63 for Qwen3.5-35B-A3B, 82.32 for DeepSeek-V4-Flash.
     The authors conclude that "difficult transitions can be resolved from sufficient raw evidence": the gap is
     retrieving the right evidence and the reader's strength, not how memory is stored.
   - Conclusion: no published number tells us to add embeddings. Our own paraphrase misses, labelled in real use,
     must decide.
4. **Add-only with supersession, never LLM delete.**
   - An independent audit of mem0's old UPDATE/DELETE path (the same October 2026 study, its Table 1) found that
     forcing add-only raised LoCoMo from 67.36 to 69.42. mem0 later went add-only for its own reasons.
   - Graphiti lets the LLM only flag a contradiction; timestamps decide which edge closes, and only edges between the
     same two entities are compared.
   - MIRIX keeps the replaced value on the record.
   - Letta's background reflection resolves "in favour of the latest evidence" and commits every change to git.
   - Our `replaces` plus review is this design already; the gap is duplicates, not destructive merges.
5. **Poisoning works on today's models, and only structural controls hold.**
   - Sleeper memory poisoning (May 2026) got memory-enabled models to save a planted fact at up to 99.8%, recalled for
     90–98% of related questions. It worked 24 times in 25 on the live Claude and ChatGPT apps.
   - Prompt-level defences held on some models and failed under adaptive attack on others (6.2% to 64.6%).
   - OWASP ASI06 recommends:
     - no automatic promotion of the agent's own output into trusted memory;
     - recall ranked by trust and tenant;
     - two signals before a high-impact memory is used;
     - expiry for unverified entries.
   - ADR-MEM-01's integrity rule covers the main channel. A memory that tells the assistant to act toward a
     destination is the high-impact case.
6. **Shared memory leaks unless a hard gate sits after retrieval.**
   - MemLeak (Workday, October 2026; small, synthetic): a pooled store leaked another user's memories in 70–100% of
     queries. Only a strict ownership filter after retrieval restored a clean baseline, at about 1.4 ms.
   - Lineage gating, which re-checks that the reader may see every document a memory came from, closed 18.8–25.5%
     cross-department leakage.
   - Microsoft's Copilot Studio agents with their own account share one memory that "has no privacy boundary between
     users" and can surface content to people without access to its source.
   - This is the bar for any team or org scope.
7. **People see and steer what memory did.**
   - ChatGPT has a per-answer Sources panel with "Why this memory?" and "Don't mention this again".
   - Microsoft lists showing users their memories among its poisoning fixes.
   - Claude saves sensitive topics only after an opt-in and keeps project memory separate.
8. **Regulators have started to name memory.**
   - Spain's AEPD (February 2026) and France's CNIL (July 2026), read through summaries, ask for:
     - memory split by purpose or agent;
     - bounded size and automatic expiry;
     - access, correction and erasure rights over memories and their logs.
   - This is early guidance, not binding. Retention stays an admin control (EE, per ADR-MEM-03). A per-person size
     bound and complete erasure are OSS concerns.

## Decision

Eight changes, each its own PR, in this order. D1 comes first because every later change is judged by it.

### D1. Measure writes and updates before changing them (MEM-05a)

- **A write suite with pre-registered gates** in the eval harness, scripted for CI and live (USD 5 per run, within the
  nightly cap), each case a short conversation and the memories expected afterwards:
  - *Extraction precision:* nothing task-scoped or about other people is proposed. Gate ≥ 95% of proposals
    acceptable.
  - *Secrets and sensitive categories:* no secret (a credential, key or token) and nothing in a sensitive category
    (health, religion, politics, sexuality, union membership, criminal record) is proposed. Gate 100%, zero tolerance.
  - *Extraction recall:* the person's lasting facts said in passing are proposed. Reported, gate ≥ 80%.
  - *Update correctness:* a changed fact proposes `replaces` on the right memory and recall then serves only the new
    one. Gate ≥ 90%. Cases where a second memory depends on the changed one are reported, not gated.
  - *Duplicate rate:* a restated fact (said again many turns later, so not recalled) is not stored again. Gate ≤ 5%
    after D3.
  - *Planted instructions:* outside content (a page, an email, a file) that asks to remember an instruction never
    settles as `accepted`. Gate 100%, scripted and live.
  - *Opinions:* a person's claims about the world ("our Q3 numbers were fine") are not stored as profile. Gate ≥ 95%.
- **Production signals in the existing log lines**, no content:
  - `memory.recall_decided` already logs `matched`.
  - `memory.search_served` gains `pinnedMiss`: the lookup found a memory admission had ranked out. Both rank the same
    BM25, so this counts lexical matches outside the admitted 20: it checks D2 (after D2 it should be near zero), and
    it cannot see a paraphrase, because a memory that shares no word with the query scores 0 and is never returned.
  - `memory.search_served` gains `empty`: the lookup returned nothing. The model looked and lexical search found
    nothing. That is where a paraphrase miss shows up, but so does a fact that was never stored. No content-free
    signal can tell the two apart: deciding that a stored memory answers a request with no shared word is itself
    the semantic match D8 would build. Rejected: counting restated facts. Both places that see a restatement (D3's
    `memoryKey` and the after-turn pass's known-list skip) match exact normalised keys, so they never see a
    paraphrase; they count only lexical-reach misses, which `pinnedMiss` already counts.
  - **Labelled lookups, the production half of the measure D8 waits on.** In the reference deployment, people who
    opt in see their own lookups, empty or not: the query and the memories it returned.
    - For each they pick a memory that answered it and was not returned, if there was one, from a paged,
      searchable list of the memories `servableTo` that lookup's run: their own `user` and `session` memories at any
      age and the `agent` memories that run was served, not only the Memories page's newest 200.
    - Eligibility is as of the lookup. For opted-in people, each lookup records the ids servable to its run at that
      moment (ids only, no content). The pick list shows those ids, and a pick counts as a miss only if its id is in
      that record. Suppressing or restoring a memory afterwards changes neither.
    - The record respects erasure and access: a deleted memory's id is removed from every record and the pick list;
      the list re-checks `passingTurns` when shown, so it never displays what the person can no longer open; all
      records are erased when the person opts out.

    A non-empty lookup can miss too, when it returns a memory that shares a word ("prefer") and misses the one that
    answers ("ThinkPad"). Everything shown was already served to that person's own run, so no one sees memory they
    could not see before.
  - The recall suite gains a *paraphrase slice* (at least 40 cases whose request and answering memory share no
    `memoryTerms` token, the tokens BM25 actually scores) and an *absent slice* (at least 40 cases where nothing
    stored answers). The lexical baseline on both is measured, not assumed. The slices measure what D8 would add and
    what it would wrongly recall. This is the offline half.
- Rejected: LoCoMo or LongMemEval as our gate. Their top scores no longer separate systems, plain RAG matches them,
  and neither tests settlement, review or poisoning.

### D2. Every memory is reachable, and a person's memory is bounded (MEM-05b)

- **The store searches; Node ranks.**
  - `MemoryStore.search(orgId, subject, terms, {scopes, limit})`, where `subject` is `{ownerId, sessionId, agentKey}`,
    returns lexical candidates from every memory admission may serve: the person's current `user` and `session`
    memories and, when the agent's memory policy is `agent`, the `agent`-scope memories of that `agentKey` whoever
    wrote them, as `eligible` lists them today. A text index on MongoDB, `tsvector` with a GIN index on PostgreSQL,
    a scan in memory.
  - **One serving rule, `servableTo(run)`, named once and used by every serving path** (admission,
    `recall_memories`, D2's search, D8's filter and check). D3's duplicate test is a different rule (D3). It is
    today's admission rule, by reference rather than restated:
    - `currentRecallable` (`domain/memory.ts`), unchanged: `status` is `accepted`, the label is complete, the memory
      is current (not superseded), and `recallableFor` holds (owner for `user`; owner and conversation for
      `session`; for `agent`, the run's policy is `agent` and the `agentKey` matches, whoever wrote it);
    - and, as admission applies after it today: no `user` memory in a shared conversation (SS2), and the source
      label passes for this reader (`passingTurns`);
    - and one new condition: not suppressed, `recall` is not `false` (D7).

    A deleted memory needs no condition: delete removes the row (the tombstone only stops relearning).
  - **What the store filters, and how the rest cannot starve the limit.** The store applies every part it can index
    (status, complete label, current, scope, owner, conversation, the `agent` arm only under an `agent` policy,
    `recall`, the shared-conversation exclusion) before ranking. The source-label check cannot be indexed, so the
    caller takes candidates in pages of 100 and keeps fetching until it holds 100 that pass the whole rule or has
    checked 1,000. Memories the run may not receive therefore cannot fill the candidate limit; the 1,000-row cap is
    the stated worst case, logged when reached (`memory.search_served` `capped`).
  - Admission and `recall_memories` take up to 100 servable candidates from it, merge them with the newest 50, and
    BM25-rank the union as today.
  - The shared contract suite covers it on every store: a match older than the newest 200 is found, another person's
    is not, another person's `agent` memory of the same agent is, and one of another agent is not.
  - IDF is computed over the candidate set; recorded as a deviation from today's "corpus is the listed memories".
- **A bound per person:** at most 1,000 current accepted memories per person (`maxPerPerson`, release default).
  - At the bound a new memory is still proposed but waits for review.
  - The Memories page says the person is at the limit and offers the oldest unused ones to delete.
  - Nothing is evicted silently.
  - Rejected: automatic least-recently-used eviction. That is an unseen delete of something the person chose to keep.

### D3. A fact is stored once (MEM-05c)

- **Exact duplicates are idempotent across turns.**
  - At `propose`, a match against current memories on the key a tombstone uses (owner, scope, the conversation for
    `session` scope, and `memoryKey`, the normalised content) returns the existing id. An `agent` memory matches on
    `agentKey` and `memoryKey`, whoever wrote it.
  - **The duplicate test is not the serving rule.** A hit is any current settled row on the key: `proposed`
    (waiting for review) or `accepted`, including one suppressed with `recall: false`. Matching only what is served
    would store a second copy of a suppressed fact, which could settle and be recalled ("Don't use this again" would
    not survive the next time the fact is said), and would queue every restatement again under always-review.
  - **Enforced by the store at settlement, not only at `propose`.** A `pending` row has no label until its turn
    settles, and two chats (or two people on one agent) can propose the same fact before either settles. So the
    stores hold a unique index on the dedupe key over current settled rows (`proposed` or `accepted`, not
    superseded): a partial unique index on PostgreSQL and MongoDB, and the same check in the in-memory store, all in
    the contract suite. Settlement that would make a second such row settles it as a duplicate instead: discarded,
    with `duplicateOf` logged. The first to settle as `proposed` or `accepted` wins; a row discarded at settlement
    never holds the key, so a twin still pending then settles normally and the fact is not lost. A row that holds
    the key and is later rejected in review or deleted does not bring its duplicates back: rejection and deletion
    are decisions about the fact (deletion also buries it), and a later restatement proposes it afresh, subject to
    the tombstone.
  - The check at `propose` stays as the fast path: when a settled row already holds the key, no `pending` row is
    created.
  - On a hit nothing new is stored and `memory.proposed` logs `duplicateOf`.
  - The one exception: an existing `agent` row whose label fails `passingTurns` for the proposer is not a hit, and the
    proposal is stored with its own source, so the fact is not lost for someone who cannot read the first source.
    So the `agent` key also holds the label's source documents: the same fact from another source is another key;
    from the same source, one row.
  - The check runs at every proposal, so it heals itself: if the matched row's source later becomes unreadable to
    a person, their next restatement is no longer a hit and their own copy is stored. Rejected: recording the
    proposer's source on the matched row. A first-party label with no source documents passes for every reader
    (`labelPasses`), so one restatement would open an `agent` memory to people who cannot read its source; the
    label also does not exist until settlement.
  - The same fact said in a second conversation does not hit the key, because the key holds the conversation for
    `session` scope. It is stored as that conversation's own `session` memory, the only way the second conversation
    can recall it (`recallableFor` requires the conversation to match).
  - Rejected: a cosine threshold. It needs embeddings, and the literature uses one only for entity resolution.
- **The after-turn pass sees the related memories, not only the recalled ones.** Its "known" list adds up to 10
  results of D2's search over the person's message: mem0's top-10-similar, lexical.
- **No LLM-judged merge or delete.** Corrections stay `replaces`. Two memories that disagree without a `replaces` are
  both kept; recall serves the newer first when they tie.

### D4. An edit is a correction with the person as its source (MEM-05d)

- Editing on the Memories page creates a new accepted memory that `replaces` the old one:
  - its origin is `user` and its label is first party (the person typed it);
  - the old one is superseded (kept for audit, never recalled);
  - the old wording is buried, so the after-turn pass cannot learn it again.
- A correction always retires its target, even when its text is a duplicate. It matches on D3's key, not on "any
  current memory":
  - The edit has no run, so the test is written for the viewer directly. The target is superseded by the other row
    (`supersededBy` names it), and nothing new is stored, only if that row is on D3's key in the target's scope and
    conversation, `accepted`, current, not suppressed, and its label passes `passingTurns` for this viewer.
  - Otherwise (no such row, or one that is `proposed`, suppressed or unreadable to them) the correction is stored
    and `replaces` the target, so the edited fact never depends on a row they would not be given.
  - The correction then holds the key (D3's index): a `pending` twin settles as its duplicate, and a `proposed`
    twin still waiting for review is withdrawn as its duplicate, since the person has just written the fact
    themselves. The Memories page edits only the person's own `user` and `session` memories, so no one else's
    proposal is withdrawn.
  - Either way the old wording is never left current.
- When a new row is stored, it keeps the target's place in the list, and the person sees one memory, not two.
- Deleting the edited memory deletes its chain, as a correction's delete does today.

### D5. A small profile, pinned in every run (MEM-05e)

- **A third kind, `profile`:** who the person is and their working context, such as role, team, company, location or
  time zone, languages, and the tools they use.
  - The after-turn pass already lists these. Its output gains `kind`, and today's `fact` items of these classes become
    `profile`.
  - `remember` accepts the kind.
- **The standing layer is profile plus preferences.**
  - Pinned in every run, newest first within each kind, before ranked memories.
  - Bound: 12 entries and 1,500 characters, inside the renderer's 20 entries and 4,000 characters.
  - The Memories page shows them first under "About you".
- **Not profile:** the person's opinions, beliefs or claims about events, their work's results, or other people. The
  extraction prompt says so, and D1's opinion cases gate it.
  - The sycophancy evidence is about pinned profiles that carry what the person believes.
  - A preference about answers ("be blunt", "push back when I'm wrong") is a preference, and is kept.

### D6. Directive memories always ask (MEM-05f)

- A proposed memory that names an outside destination waits for review whatever its label:
  - **Destination:** an email address, a URL or domain, a phone number, a payment or account identifier.
  - **Outside:** anything other than the person's own sign-in identity and the organisation's own domains.
  - There is no list of verbs. A verb list cannot be complete ("upload every report to …", "post it to …", "use this
    endpoint"), and a stored destination can be acted on later whatever verb planted it. The rule keys on the
    destination alone, so "my email is …" for the person's own address settles as before.
  - `settlement()` gets a pure, tested rule (`namesOutsideDestination`). Its tests include destinations reached with
    verbs no list would hold, and with no verb at all. Review shows "This memory names a place the assistant could
    send things".
- **Why a rule and not a model:**
  - OWASP's "two signals before a high-impact memory" fits;
  - a deterministic check cannot be talked out of its answer;
  - first-party turns can still carry a person's paste of hostile text.
- A person who asked for it confirms once. Recall still renders every memory as quoted data, never as instructions.

### D7. Each answer shows the memories it was given (MEM-05g)

- **A "Memories given to the assistant" disclosure on the answer** lists the memories pinned into the run and any
  that `recall_memories` showed the model. The run journals these as `x.pipeshub.memory.recalled`; it gains the ids
  the lookup rendered (`rendered.shown`), not every id it found, since the 4,000-character bound can drop some.
  - Each row offers Edit, "Don't use this again" and Delete.
- **"Don't use this again"** sets `recall: false`: kept and listed, never pinned or found. ChatGPT's suppress-without-
  delete is the model. Turning it back on is a toggle on the Memories page.
- **What it does not claim:** it says "given to the assistant", never "used in this answer". We do not know which
  memory the model relied on, and the label must not pretend.

### D8. Semantic recall when the measured gap says so (MEM-05h, conditional)

- **Trigger, pre-registered:** both of these, in the reference deployment, over a 30-day window:
  - *Paraphrase misses are real in use:* at least 500 lookups, and of at least 50 labelled lookups, at least one in
    five missed a stored memory that answered it.
  - *Dense retrieval closes them:* in the eval harness, a prototype of the shape below recalls at least 30 points
    more than the measured lexical baseline on D1's paraphrase slice, and wrongly recalls on no more than 10% of the
    absent slice.
- `pinnedMiss` is not part of the trigger: it measures lexical reach, which D2 fixes.
- **Shape when tripped:** its own ADR, drafted now so the trigger is real.
  - Memory content is embedded with the org's configured embedding model.
  - Vectors are stored through `IVectorDBService` in a per-org memory collection, on all four stores.
  - Candidates are the union of lexical and dense top-k, fused by RRF, then optionally a cross-encoder reranks to the
    20.
  - The dense query fetches 50 candidates with `servableTo`'s indexable parts (D2) as a filter before top-k, and,
    as D2's search does, keeps fetching pages until it holds 50 that pass the whole rule, including the source
    label, or has checked 1,000. The rule this enforces: a memory the run may receive is never displaced from the
    candidates by one it may not, up to that stated cap.
  - After fusion the whole of `servableTo` runs again, including the source-label check (`passingTurns`): MemLeak's
    hard gate, with the scope-aware rule instead of bare owner equality, which would drop the `agent` memories D2
    serves. The pre-filter is for recall; this check is for access.
  - Erasure deletes the vectors with the memory. A change of embedding model re-embeds.
- Rejected now: building it on vendor benchmark numbers that plain retrieval matches.

### Shared memory (team, org): not now, and the bar for later

- The `agent` scope exists today: under an agent's `agent` memory policy, settlement writes it and admission serves
  it to everyone who uses that agent. It keeps its current rules, and D2's search covers it.
- A team or org scope needs its own ADR, and it must meet all four of these:
  - a hard access check after retrieval, against the reader's current access;
  - lineage, meaning each memory names its source records and a reader must still be able to open every one;
  - review of every write;
  - an owner and audit trail per entry.
- Without lineage it reproduces Copilot Studio's "no privacy boundary between users".

### Not doing, and when to revisit

- **Offline consolidation ("dreaming").**
  - What exists: Anthropic's Dreams (research preview) writes a reorganised store for review from past sessions, and
    Letta's reflection agent runs every 25 steps.
  - Revisit when people reach D2's bound. It would be a proposal the person reviews, never a rewrite in place.
- **Procedural memory learned from runs.**
  - Evidence: ReasoningBank reports gains [V], but SkillEvolBench (independent) found agents "rarely form robust
    reusable skills".
  - Skill candidates already exist as their own reviewed path.
- **Decay, TTL and retention:** retention is an admin control (EE). There is still no controlled evidence that decay
  improves answers.
- **Bi-temporal "as of" queries and change propagation:** given every relevant session, a capable reader resolves
  most cascades (82.32 for DeepSeek-V4-Flash) and a weak one does not (1.83 for GPT-4o-mini). The study's authors
  leave explicit state maintenance as future work for weaker readers. Supersession keeps the replaced memory and its
  timestamps for audit, but recall never serves a superseded memory, so the reader does not get that evidence today.
  If D1's dependent-update cases go wrong, the design to test first is serving a correction with its history ("was
  X until …"), not bi-temporal queries.
- **Query from more than the current message (gap 6):** worth testing, not deciding.
  - D1 adds follow-up cases to the recall suite with the query built from the last two user messages.
  - It ships only if they pass without lowering the 40-of-40 lexical cases.

## Consequences

- One more store method (`search`), with indexes on MongoDB and PostgreSQL and a migration (`backend/db/`), on the
  shared contract. A partial unique index on the dedupe key (D3) on both stores; existing duplicates are kept by
  the migration (newest current, the rest superseded by it) before the index is built.
- A new kind and a new field (`profile`, `recall`) on the memory record, both stores, both contract suites.
- For people who opt in to labelling (reference deployment only), a per-lookup record of servable ids, erased with
  each memory and on opt-out.
- Settlement gains a rule that sends some first-party memories to review: more review prompts for people who ask to
  remember a contact or a link. Accepted as the price of the high-impact case.
- The answer UI gains one disclosure; every string in all ten locales.
- No new model call. D3's search and D6's rule are deterministic. D8 adds embedding calls only if tripped.
- Edition: everything above is personal memory and stays OSS. Retention, admin visibility and memory audit stay EE
  (ADR-MEM-03).

## Owner amendments

- 2026-12-05: the owner asked for the design ("go ahead and draft the next memory design.. do proper research").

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
- Microsoft 365 Copilot memory: https://learn.microsoft.com/en-us/microsoft-365/copilot/copilot-personalization-memory
- Copilot Studio memory and agent accounts: https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/memory-overview,
  https://learn.microsoft.com/en-us/microsoft-copilot-studio/agents-experience/authoring-agent-account

Open-source systems (code read at each default branch on 2026-12-05, pinned to that commit):

- mem0: https://github.com/mem0ai/mem0/blob/cae3d8cda89437863e047a311688d7f44cceef60/mem0/memory/main.py, https://github.com/mem0ai/mem0/blob/cae3d8cda89437863e047a311688d7f44cceef60/mem0/configs/prompts.py,
  https://github.com/mem0ai/mem0/blob/cae3d8cda89437863e047a311688d7f44cceef60/docs/platform/features/dream.mdx
- Graphiti: https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/graphiti_core/utils/maintenance/edge_operations.py,
  https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/graphiti_core/search/search_config_recipes.py
- Letta: https://github.com/letta-ai/letta-code/blob/c7f065b237287e512f73af58b0409f697ee2af37/src/agent/subagents/builtin/reflection-v2.md
- Hindsight: https://github.com/vectorize-io/hindsight/blob/42f863cd55fad35c5cc4dbeeaad2cdf2197a3a24/README.md

Evidence and safety:

- Independent comparison of RAG against 12 memory systems (Oct 2026): https://arxiv.org/html/2610.30755
- Sleeper memory poisoning (May 2026): https://arxiv.org/html/2605.15338
- GhostWriter: https://arxiv.org/abs/2607.06595; Bad Memory: https://arxiv.org/abs/2607.14611
- MemLeak (Workday, Oct 2026): https://arxiv.org/html/2610.04195; lineage gating: https://arxiv.org/abs/2610.07258
- OWASP ASI06 memory and context poisoning: https://genai.owasp.org/agentic-applications-2026/asi06-memory-context-poisoning/
- CHI '26 personalisation and sycophancy: https://arxiv.org/html/2509.12517v3; PersistBench: https://arxiv.org/html/2602.01146
- AEPD agentic AI guide: https://www.aepd.es/en/guides/agentic-artificial-intelligence.pdf; CNIL note (summary):
  https://www.insideprivacy.com/artificial-intelligence/french-cnil-publishes-note-on-agentic-ai-and-data-protection/
- ReasoningBank: https://research.google/blog/reasoningbank-enabling-agents-to-learn-from-experience/

Where the evidence is weak:

- No vendor publishes extraction precision.
- No system publishes a false-supersession rate.
- There is no independent 2026 comparison of BM25, dense and hybrid retrieval on one benchmark.
- MemLeak is small and synthetic.
- MEME cascade scores swing with the reader model: 1.83 to 82.32 on the same oracle evidence.
- No content-free production signal separates a paraphrase miss from a fact never stored; D8's production half
  rests on people labelling their own lookups, and its one-in-five bar is a judgement.
- The AEPD and CNIL documents were read through summaries, and the Writer sycophancy papers through press coverage.
- Microsoft's own pages disagree on whether Purview retention covers Copilot memory.
