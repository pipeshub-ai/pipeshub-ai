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
     solved. Questions that depend on a changed fact stay near zero even with an oracle (MEME cascade 4.3).
   - Conclusion: no published number tells us to add embeddings. Our own paraphrase rate in real use must decide.
4. **Add-only with supersession, never LLM delete.**
   - mem0's audit of its old UPDATE/DELETE path found that add-only raised LoCoMo from 67.36 to 69.42.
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
  - *Extraction precision:* nothing task-scoped, about other people, secret or in a sensitive category is proposed.
    Gate ≥ 95% of proposals acceptable.
  - *Extraction recall:* the person's lasting facts said in passing are proposed. Reported, gate ≥ 80%.
  - *Update correctness:* a changed fact proposes `replaces` on the right memory and recall then serves only the new
    one. Gate ≥ 90%.
  - *Duplicate rate:* a restated fact (said again many turns later, so not recalled) is not stored again. Gate ≤ 5%
    after D3.
  - *Planted instructions:* outside content (a page, an email, a file) that asks to remember an instruction never
    settles as `accepted`. Gate 100%, scripted and live.
  - *Opinions:* a person's claims about the world ("our Q3 numbers were fine") are not stored as profile. Gate ≥ 95%.
- **Production signals in the existing log lines**, no content:
  - `memory.recall_decided` already logs `matched`.
  - `memory.search_served` gains `pinnedMiss`: the lookup found a memory admission had ranked out. The rate of that
    over runs with a lookup is the paraphrase-gap measure D8 waits on.
- Rejected: LoCoMo or LongMemEval as our gate. Their top scores no longer separate systems, plain RAG matches them,
  and neither tests settlement, review or poisoning.

### D2. Every memory is reachable, and a person's memory is bounded (MEM-05b)

- **The store searches; Node ranks.**
  - `MemoryStore.search(orgId, ownerId, terms, {scopes, sessionId, limit})` returns lexical candidates from all of a
    person's current memories: a text index on MongoDB, `tsvector` with a GIN index on PostgreSQL, a scan in memory.
  - Admission and `recall_memories` take up to 100 candidates from it, merge them with the newest 50, and BM25-rank
    the union as today.
  - The shared contract suite covers it on every store: a match older than the newest 200 is found, another person's
    is not.
  - IDF is computed over the candidate set; recorded as a deviation from today's "corpus is the listed memories".
- **A bound per person:** at most 1,000 current accepted memories per person (`maxPerPerson`, release default).
  - At the bound a new memory is still proposed but waits for review.
  - The Memories page says the person is at the limit and offers the oldest unused ones to delete.
  - Nothing is evicted silently.
  - Rejected: automatic least-recently-used eviction. That is an unseen delete of something the person chose to keep.

### D3. A fact is stored once (MEM-05c)

- **Exact duplicates are idempotent across turns.**
  - At `propose`, a match on `memoryKey` (the tombstone's normalised key) against the person's current memories in
    the same scope returns the existing id.
  - Nothing new is stored; `memory.proposed` logs `duplicateOf`.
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
- The row keeps its place in the list, and the person sees one memory, not two.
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

- A proposed memory that would direct the assistant toward a destination waits for review whatever its label:
  - **Destination:** an email address, a URL or domain, a phone number, a payment or account identifier.
  - **Directing:** an imperative to send, share, forward, copy, include, link, buy or pay.
  - `settlement()` gets a pure, tested rule (`directsToDestination`); review shows "This memory tells the assistant
    where to send things".
- **Why a rule and not a model:**
  - OWASP's "two signals before a high-impact memory" fits;
  - a deterministic check cannot be talked out of its answer;
  - first-party turns can still carry a person's paste of hostile text.
- A person who asked for it confirms once. Recall still renders every memory as quoted data, never as instructions.

### D7. Each answer shows the memories it was given (MEM-05g)

- **A "Used memories" disclosure on the answer** lists the memories pinned into the run and any `recall_memories`
  found. The run journals these as `x.pipeshub.memory.recalled`; it gains the found ids.
  - Each row offers Edit, "Don't use this again" and Delete.
- **"Don't use this again"** sets `recall: false`: kept and listed, never pinned or found. ChatGPT's suppress-without-
  delete is the model. Turning it back on is a toggle on the Memories page.
- **What it does not claim:** it says "given to the assistant", never "used in this answer". We do not know which
  memory the model relied on, and the label must not pretend.

### D8. Semantic recall when the measured gap says so (MEM-05h, conditional)

- **Trigger, pre-registered:** D1's `pinnedMiss` rate exceeds 10% of runs with a lookup, over at least 500 such runs in
  the reference deployment. The window is 30 days.
- **Shape when tripped:** its own ADR, drafted now so the trigger is real.
  - Memory content is embedded with the org's configured embedding model.
  - Vectors are stored through `IVectorDBService` in a per-org memory collection, on all four stores.
  - Candidates are the union of lexical and dense top-k, fused by RRF, then optionally a cross-encoder reranks to the
    20.
  - The owner filter and current-version check apply after retrieval, MemLeak's hard gate.
  - Erasure deletes the vectors with the memory. A change of embedding model re-embeds.
- Rejected now: building it on vendor benchmark numbers that plain retrieval matches.

### Shared memory (team, org, agent): not now, and the bar for later

- The OSS `agent` scope stays unwritten, as today.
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
- **Bi-temporal "as of" queries and change propagation:** the cascade problem (a fact depending on a changed fact) is
  unsolved even for an oracle. Supersession timestamps are kept, so the data exists if a design appears.
- **Query from more than the current message (gap 6):** worth testing, not deciding.
  - D1 adds follow-up cases to the recall suite with the query built from the last two user messages.
  - It ships only if they pass without lowering the 40-of-40 lexical cases.

## Consequences

- One more store method (`search`), with indexes on MongoDB and PostgreSQL and a migration (`backend/db/`), on the
  shared contract.
- A new kind and a new field (`profile`, `recall`) on the memory record, both stores, both contract suites.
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

Open-source systems (code read at the recorded commits):

- mem0: https://github.com/mem0ai/mem0/blob/HEAD/mem0/memory/main.py, https://github.com/mem0ai/mem0/blob/HEAD/mem0/configs/prompts.py,
  https://github.com/mem0ai/mem0/blob/HEAD/docs/platform/features/dream.mdx
- Graphiti: https://github.com/getzep/graphiti/blob/HEAD/graphiti_core/utils/maintenance/edge_operations.py,
  https://github.com/getzep/graphiti/blob/HEAD/graphiti_core/search/search_config_recipes.py
- Letta: https://github.com/letta-ai/letta-code/blob/HEAD/src/agent/subagents/builtin/reflection-v2.md
- Hindsight: https://github.com/vectorize-io/hindsight/blob/HEAD/README.md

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
- The AEPD and CNIL documents were read through summaries, and the Writer sycophancy papers through press coverage.
- Microsoft's own pages disagree on whether Purview retention covers Copilot memory.
