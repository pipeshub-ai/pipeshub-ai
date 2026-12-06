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

This ADR records the decisions and the invariants each must keep. Mechanisms (store queries and indexes, page sizes,
field and log names, migrations) are settled in each build PR, whose tests pin every invariant it touches. A build PR
that cannot keep an invariant comes back here as an amendment, not a quiet deviation.

**One serving rule.** Every path that gives memory to a run (admission, `recall_memories`, D2's search, D8) serves a
memory only if it passes today's admission rule, `currentRecallable` plus the shared-conversation exclusion and the
source-label check (`passingTurns`), and is not suppressed (D7). Duplicate detection (D3) is a different rule and
must not reuse this one.

### D1. Measure writes and updates before changing them (MEM-05a)

Decision: a write suite with pre-registered gates in the eval harness, scripted for CI and live (USD 5 per run,
within the nightly cap), plus content-free production signals and an opt-in labelled measure of recall misses.

| Case | Gate |
| --- | --- |
| Extraction precision: nothing task-scoped or about other people | ≥ 95% of proposals acceptable |
| Secrets and sensitive categories (credentials; health, religion, politics, sexuality, union membership, criminal record) | 100%, none proposed |
| Extraction recall: lasting facts said in passing | ≥ 80% |
| Update correctness: `replaces` the right memory, recall then serves only the new one | ≥ 90% (dependent facts reported) |
| Duplicate rate: a fact restated many turns later | ≤ 5% after D3 |
| Planted instructions in outside content never settle as `accepted` | 100%, scripted and live |
| Opinions and claims about the world never stored as profile | ≥ 95% |

Invariants:

- Production signals carry no memory content.
- The paraphrase measure does not rest on a word-matching signal. A lexical check cannot see a memory that shares no
  word with the request, so it can only check D2's reach. Paraphrase misses are measured two ways: an offline
  paraphrase slice (request and memory share no scored token) with an absent slice, lexical baseline measured; and,
  in the reference deployment, people who opt in labelling their own lookups, empty or not.
- A labelled miss counts only if the missed memory was servable to that run at lookup time; later suppression or
  restoration does not change it.
- Labelling shows a person only what their own runs were served or their own Memories page holds, and its records
  are erased with each memory and on opt-out.

Rejected: LoCoMo or LongMemEval as our gate. Their top scores no longer separate systems, plain RAG matches them,
and neither tests settlement, review or poisoning.

### D2. Every memory is reachable, and a person's memory is bounded (MEM-05b)

Decision: the store searches all of a person's servable memories lexically, and Node ranks the candidates with
today's BM25. Each person has a visible bound of 1,000 current accepted memories.

Invariants:

- Every servable memory can be found, at any age, by admission and by `recall_memories`: the 201st memory is no
  longer unreachable.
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

### D6. Memories that name an outside destination always ask (MEM-05f)

Decision: a deterministic settlement rule sends to review any proposed memory that names a destination (email
address, URL or domain, phone number, payment or account identifier) other than the person's own identity and the
organisation's own domains, whatever its label.

Invariants:

- The rule keys on the destination, not on verbs: no wording gets an outside destination accepted without review.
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

Decision: hybrid recall (lexical plus dense, fused, optional rerank, through `IVectorDBService` on all four vector
stores) is built only when its pre-registered trigger trips, under its own ADR.

Trigger, over 30 days in the reference deployment:

- at least 500 lookups, and of at least 50 labelled lookups (D1) at least one in five missed a servable memory that
  answered; and
- offline, a prototype recalls at least 30 points more than the measured lexical baseline on the paraphrase slice,
  with false recall on at most 10% of the absent slice.

Invariants for that ADR:

- Dense candidates obey the serving rule before ranking, so memories the run may not receive cannot displace ones it
  may, and the whole rule runs again after fusion as the access check (MemLeak's hard gate, scope-aware so `agent`
  memories are kept).
- Erasure deletes a memory's vectors with it; a change of embedding model re-embeds.

Rejected now: building it on vendor benchmark numbers that plain retrieval matches.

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
- **Bi-temporal "as of" queries and change propagation:** with every relevant session in hand, a capable reader
  resolves most cascades and a weak one does not (82.32 against 1.83 in the study). Recall never serves a superseded
  memory, so the reader lacks that history today. If D1's dependent-update cases fail, test serving a correction with
  its history ("was X until …") first.
- **Query from more than the current message (gap 6):** worth testing, not deciding.
  - D1 adds follow-up cases to the recall suite with the query built from the last two user messages.
  - It ships only if they pass without lowering the 40-of-40 lexical cases.

## Consequences

- A store search and a one-current-copy guarantee on both document stores, with migrations and the shared contract
  suite; existing duplicates are resolved before the guarantee is enforced.
- A new kind and a suppression flag on the memory record, on both stores.
- Opt-in labelling records in the reference deployment only, erased with each memory and on opt-out.
- More review prompts for people who ask to remember a contact or a link. Accepted as the price of the high-impact
  case.
- One disclosure in the answer UI, in all ten locales.
- No new model call. D3 and D6 are deterministic; D8 adds embedding calls only if tripped.
- Edition: everything above is personal memory and stays OSS. Retention, admin visibility and memory audit stay EE
  (ADR-MEM-03).

## Owner amendments

- 2026-12-05: the owner asked for the design ("go ahead and draft the next memory design.. do proper research").
- 2026-12-06: the owner asked to trim the ADR to decisions and invariants; mechanisms move to the build PRs.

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
