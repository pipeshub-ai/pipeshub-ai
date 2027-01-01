# ADR-MEM-06: The record is the memory: evidence first, a hierarchy rendered by code, and three honest answers

- Builds on: ADR-MEM-01 (settlement reads integrity), ADR-MEM-02 (lasting facts said in passing), ADR-MEM-03 (recall
  by the request, lookup, tombstones), ADR-MEM-04 (forget asks the person), ADR-MEM-05 (measured, bounded, stored
  once, re-checked).
- Amends: ADR-MEM-01 and ADR-MEM-02 (one rule, E4); ADR-MEM-05 D5, D7, D10 and D11, its serving rule and its "no
  new model call" consequence.
- Supersedes: ADR-MEM-05 D8 and D12, its rule that personal memory never uses the vector interface, and three
  entries of its "Not doing" list (search over past conversations, bi-temporal data, a memory graph). The full
  table is under "What happens to ADR-MEM-05".
- Evidence: the public memory benchmarks and the papers that analyse them, the code on main, and three rounds of
  independent design review with probes. Sources are listed at the end of Decision, each checked against its primary page.
  Work not peer reviewed is marked as a preprint. Every external figure is as its source reports it; none was
  re-run by us.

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

### Terms

- **Part.** One version of one message part: `user` (the person's text) or `answer` (the assistant's text).
- **Origin.** How a range of a `user` part got there: typed, pasted, attached, or unknown.
- **Holder.** What a derived item hangs from: a part's content key, or the root id of a kept memory's correction
  chain. Never a claim id and never a version.
- **Claim.** One typed, dated statement taken from a typed range of a `user` part, with the exact span that
  supports it.
- **Scope.** Where a statement lives: a conversation, an agent, a person, a project, or a shared group.
  **Audience:** who can read the conversation it was said in.
- **Kept memory.** The governed memory rows of ADR-MEM-01 to ADR-MEM-05.
- **Authority.** The document store (MongoDB or PostgreSQL). **Projection:** an index or graph entry derived
  from it.
- **Citation.** The reference to a system-of-record block that an answer or a memory rests on: record, revision,
  block, span, quote, hashes and when it was read. One shape for both.
- **Card.** One memory item as shown to the model: id, kind, both dates, who said it, the text and its quote.

## Decision

Twenty-four decisions. Like ADR-MEM-05, this ADR records decisions and the invariants each must keep; store queries,
field names, page sizes and prompt wording are settled in the build PRs, whose tests pin every invariant they
touch. A build PR that cannot keep an invariant comes back here as an amendment. Bounds and percentages are
starting points, fixed from measurement.

The design in six sentences: **the record is the memory. Memory reads only what the person typed; it never reads
its own output. Every memory cites the block it rests on and can be checked against it. Everything above the raw text is computed by code from dated claims. An item is served only where
its audience allows. An answer names its evidence or says which of three things happened: found, nothing there,
or could not check.**

Memory stays inside the agent harness, behind the org's Labs flag, as ADR-MEM-05 decided.

### E1. Raw conversation parts are the evidence, addressed by version

Decision: each message is registered as versioned parts. A part's content key is a hash of its author, speaker,
original timestamp and text. It contains no scope and no container.

Invariants:

- A conversation is not immutable: answers are regenerated, messages edited or removed, conversations forked,
  moved between projects, shared and deleted. Every such change updates part versions and holders; none is
  missed (E6).
- A fork carries the same content key and adds a holder; a move changes a holder's scope and audience and no
  key. Nothing is extracted twice and no reference dangles.
- An item lives while it has a holder. When the last holder goes, the item and everything derived from it go in
  the same transaction.
- Tool results are never registered as parts.
- Existing messages are registered as found; text overwritten in the past is not reconstructed.

Rejected: addressing evidence by message id (a regenerate leaves stale evidence); a scope inside the content key
(a moved conversation would be re-keyed, re-extracted, and lose its references and decisions).

### E2. Five levels and four tiers; everything above claims is rendered by code

Decision: levels are part, claim, session page, topic and period pages, and `MEMORY.md` (the standing layer and
an index). Tiers are the standing layer, a bounded active set per person, the index, and the transcripts.

Invariants:

- Session, topic and period pages and `MEMORY.md` are rendered at read time from what the reader may see. No
  model-written summary is stored.
- Activation of the active set is a pure function of the person's own statements: kind, how many distinct typed,
  first-party statements on distinct days say it, and how recently. Serve counts are never an input.
- An instruction or preference said in at least three such statements becomes one kept-memory proposal whose
  text is a verbatim span of the person's message, through settlement and review. A fork or an import does not
  count. A negation cancels.
- Demotion removes an item from a tier, never from the record. ADR-MEM-05's "decay: not doing" reads as "no
  deletion or down-weighting of the record by age".
- The standing layer and the active set are served from the authority when the index is down.
- Model-written roll-ups are built only if a pre-registered measure shows that evidence was served and the
  answer was still wrong on summarization and multi-hop questions at scale; then under their own decision.

Rejected: stored prose roll-ups now; promotion by access count (memory reading itself; what was served first
wins); idle consolidation.

### E3. One authority; projections in memory's own collections

Decision: the document store holds the authoritative rows and decides every mutation. A managed vector
collection and memory's own graph collections are projections.

Invariants:

- No text is served from a projection.
- The vector collection is a managed collection type, so the embedding-model guard and rebuild coordination
  apply. It is partitioned by a generic partition key (a person, or a shared group), and no call exists without
  one. Every entry carries the org id; deletes are by filter. This supersedes ADR-MEM-05's rule that personal
  memory never goes through the vector interface, and keeps what that rule protected: a mandatory partition, the
  gate after retrieval, and erasure.
- Memory fuses single-leg results itself with one constant, so scores mean the same on every store.
- Graph collections are memory's own, outside the generic transaction set, read and written with explicit org
  and partition filters. Nothing is written to the record or entity collections.
- A link from a memory item to an existing entity or record is stored as an id on memory's side, never as an
  edge on that node. It is made only on a single unambiguous exact or alias match that passes the permission
  probe, or for a record the person attached. No traversal from an org node reaches memory.
- Both document stores, all four vector stores and all three graph stores are implemented and tested.

Rejected: memory as rows of the shared record collection (listed, counted and reindexed by methods that never
see the gate); a raw, unmanaged vector collection; relation triples and graph diffusion.

### E4. Provenance is per part and computed by code; conversations carry a reference set

Decision: a `user` part's label is its attachments' sources. An `answer` part's label is its run's own-work
label without the memory it was given. Each conversation keeps one growing reference set of the holders it was
ever given, and each answer records the holders that reached its run. Who else may read that answer is checked
against that record whenever it is shown, not only when it is written.

Invariants:

- A label never contains another turn's label. The model never chooses or narrows one.
- A claim's label is the join of its supporting parts' labels.
- An answer is served outside its conversation only by a deliberate tool call, and only while every holder in
  its reference set exists, is current and may be served to the reader. Another conversation's answer brings its
  own set with it, so the check never recurses.
- An erased holder becomes a marker that never passes. Memory-off suspends a holder until it is turned on again.
  Sharing does not suspend: it widens the holder's audience, which only changes where an item may go.
- A proposal from the after-turn step whose quote is verified in the person's own message takes that part's
  label and integrity (amends ADR-MEM-01 and ADR-MEM-02).
- A `remember` proposal from a conversation that was given memory carries the reference set, unless it is a
  verbatim span of the person's message. When a referenced holder is erased, the kept memory is put to the
  person.
- **The reader check.** The audience rule (E7) holds when memory is served. A conversation's audience can widen
  later: a share, a move into a project, a team added. So a reader other than the answer's actor sees an answer
  only while every holder that reached it passes for that reader. The check runs each time the answer is shown,
  with the reader's own identity, on every surface that shows it: the conversation read, the live stream, a
  fork, an export of the conversation, and the history and summary given to another participant's run. It is
  the per-reader check that turn labels already get for record sources (`passingTurns`), extended to holders.
- A holder passes for a reader who is in the current audience of a conversation that holds it. For a part,
  that is a conversation holding its content key. For a kept memory, it is a conversation it was learned in,
  and its source label must also pass. A kept memory held by no conversation passes only for its author. An
  erased holder never passes.
- An answer that fails is shown as the stub a turn gets when its record label fails: no text, no holder, no
  count, and nothing to say that memory was the reason. The check fails closed when it cannot run. A set past
  the reference cap counts as unknown and passes only for the actor. The actor always sees their own answers
  (E8).
- The holders that reached a run are the ones it was given plus the recorded sets of every turn and summary its
  model saw. In a one-person conversation that is the conversation's growing set, so a restatement two turns
  later carries the holders with it. Another participant's run sees only the turns that pass for them, so its
  answers do not inherit holders that person cannot read.
- **Release.** The actor may release one answer, or every answer the conversation holds so far, to the
  conversation's readers. A release covers only the actor's own statements and kept memories. Record sources
  in a label are still checked per reader, and an erased holder still never passes. A release is journaled, can
  be withdrawn, and is never inferred from a share. Where the control appears is the sharing feature's decision.
  Memory supplies only the check and the release.

Rejected: turn-level label joins for memory (labels grow without bound and memory decays with ordinary record
churn); model-written lineage; per-answer references that stop at the answer that was served (a restatement two
turns later escapes). For a conversation whose audience widens later:
- withholding memory from every conversation that could be shared: every conversation can be, so memory would
  be off everywhere, or the person would have to promise never to share;
- checking only at the moment of a share, or rewriting the transcript then: a move into a project or a team
  added widens the audience with no share, a holder erased later would still show, and the actor would lose
  their own record;
- a warning and consent at share time as the protection: the sharer cannot see which answers drew on which
  statements, and one moment's consent does not cover later changes to the audience. A sharing screen may still
  warn, on top of the check;
- trusting the model to leave memory out of what it writes, or gating only citation text: a restatement does
  not cite.

### E5. Claims come only from what the person typed

Decision: one background model call per batch of the person's new messages writes typed, dated claims. It is
shown the target messages' typed ranges, the person's earlier typed messages in the same conversation, an
attribute registry, and the time and zone. Nothing else.

Invariants:

- Answers, tool results, other claims and memory text are never inputs.
- A claim cites the parts it rests on (E21), and each cited quote is a verified substring of a typed range. Every name, number and date in a claim occurs in a
  supporting part; each such part is a support, and the claim is deleted when any support loses its last holder.
- Pasted, attached and unknown-origin ranges never become claims about the person.
- A claim carries its kind, an assertion type (current, past, planned, hypothetical, negated), an optional
  condition (a verbatim span), event time, said time, zone, and whether it is **contextual**: it leans on
  something the person did not type. Contextual claims are reached by a tool only.
- A claim's id contains no model output: author, content key, extractor generation, ordinal. Output is
  journaled once per content key and generation; one generation is active per person and switched atomically.
- Sensitive categories are never claims.

Rejected: claims from assistant or tool text (a deleted fact returns through a restatement, events are counted
once per recall, an old value becomes current); content-hashed claim ids; model-proposed links between claims.

### E6. Durable write jobs and one conversation write seam

Decision: the conversation repository is the single write seam on both document stores. It appends a generic
change row in each mutation's transaction and mints a content revision per message. Every memory write that
follows an event is a durable, idempotent job fed by a row written in that event's transaction.

Invariants:

- No module other than the repository writes conversation rows; an architecture test proves it.
- A part reconciler compares the conversation store with memory's part rows and repairs any difference.
- The observation job commits under locks on the parts it read, and only if each still has a current holder
  with memory on. Every part is pending, observed, failed or unobservable; a query reports parts in scope that
  are not observed.
- The job has its own budget line, call context and switch. The after-turn step is unchanged.
- Settlement runs as a durable job, not as an in-process observer.

### E7. The serve gate

Decision: one component is the only way memory text leaves. It asks a scopes port
`mayServe(subject, item)`, where the subject is the actor, the run's agent, its conversation, that
conversation's audience and the path (hook, tool, export), and the item carries its scope, author and the
audience it was said in.

Invariants, each checked at the moment of serving:

- **The audience rule:** an item is served into a run only if the audience of the run's conversation is a
  subset of the audience of the conversation that holds the item. The author is always in the audience of their
  own statement. The rule holds by hook and by tool alike. Container only orders relevance.
- The test compares current audience descriptors (owner, shared users, shared teams, open project), never
  expanded member lists, and denies wherever containment is not provable.
- Conversation scope needs the same conversation and the author as the actor; agent scope the same agent and policy; shared scopes a
  current membership. A scope filter on a tool can only narrow.
- Export and the Memories page show a person their own statements and feed no model; there the author is enough.
  They are not run recall and never call the serve gate, which answers "off" for a paused person and needs the
  run's conversation: pause keeps a person's memories for them to see, edit and delete.
- Person memory reaches a run of an agent only if the person owns the agent and published the version that is
  running, or turned that on for the agent as it is now; a version with no recorded publisher counts as published by
  someone else. Owning alone is not enough: a member's removal hands their agents to an heir and publishes nothing,
  so the heir's memory stays out of instructions they did not write. An owner whose running version names no
  publisher (one migrated from before versions) gets their memory there only once they publish a changed version
  of their own, since a save that changes nothing publishes no version (PR #9251). The built-in assistant is always
  allowed. An opt-in is bound to the version it was given for: it lapses when a new version is published. A new
  version the owner published themselves needs no opt-in, by the owner rule above; any other new version needs a
  new one.
- A batched read of the conversation store (messages before sessions where they are separate reads, so a change
  between them is seen in its newer state) confirms that a holder's part version is current, in a
  conversation that exists and has memory on, and returns its scope and audience. Where they are separate reads,
  each message's version is read again after the sessions and the read is retried when it moved, so a superseded
  version is never paired with an audience read after it. So a delete, a move, a
  visibility change, a share or memory-off takes effect at once.
- No decision of the person hides the item (E19); its status and its citations' verification allow the path
  (E23); its label passes for the reader; every referenced holder passes; its integrity and origin allow the
  path (E11).
- A policy, switch or directory that cannot be read makes memory unavailable for that run: nothing is injected,
  tools answer "incomplete", writes stay pending. It is never read as "off" or as "always review".
- **Any memory serve makes the run private for the flow rule**, so a later outward send is held, whichever came
  first. That fact is not part of the answer's label: which readers see the answer is decided by E4's reader
  check, not by the flow rule. A proposal to a scope with a wider audience than what the run was served is refused or goes to the
  person's own review.

Rejected: a check of the actor against a scope without the run (a tool could name another agent's or
conversation's scope); ordering by container alone (a private project conversation leaks into one the members
read).

### E8. Changes and erasure: reconcile, do not replay, and state the bound honestly

Decision: every conversation change is handled by the same steps in the authority, and projections are
reconciled against it.

Invariants:

- Deleting a holder deletes what only it held, replaces it by a marker in every reference set that names it,
  redacts its id from those conversations' journals, and rebuilds their compaction summaries.
- Projection writes verify against a fresh primary read after writing. A full reconciliation per partition runs
  on a stated period for ever, with a sweep for partitions whose owner is gone.
- The guarantee: the authority is erased in the deleting transaction and nothing erased is served from then on;
  an orphan in a projection lives at most one period.
- What cannot be withdrawn is said plainly: text a model already saw; answers already written, including
  restatements in a conversation's own transcript and what a rebuilt summary takes from them, for their actor
  and for readers who already saw them (any other reader gets E4's reader check, where an erased holder never
  passes); an engine's instruction file.

### E9. Currency: what is true now is computed at read, by a published rule

Decision: claims are immutable; "current" is computed over the candidates on a slot.

Invariants:

- Candidates are first-party, typed, non-contextual claims with a current assertion that pass the gate, minus
  those the person hid, plus the person's corrections.
- The attribute registry is code-owned. Each attribute is single or multi valued and is about the person or
  about a context. Person attributes resolve by time across every scope the audience rule allows; context
  attributes resolve in the nearest scope that has a candidate. Unregistered and multi-valued attributes return
  a dated list.
- A read takes two times, when the fact holds and what was known when, both defaulting to now (E24).
- Candidates rank by time said; an event time is only the start of validity. A negation ends the value it
  negates. Different values said on the same day are a conflict, returned together.
- Imported claims never outrank first-party ones. Kept memories are shown beside the result, not ranked.
- A newer claim that cannot be shown, or a part in scope that is not observed (pending, failed or
  unobservable, E6), makes the result incomplete.

### E10. Three outcomes, and cite or abstain

Decision: every hook and tool answers results, none, or incomplete with reasons.

Invariants:

- "Nothing in memory" is said only when every call returned none. None requires the partition's projection to
  have caught up with the authority.
- An exact answer (every item matching a predicate: a count, sum, list, order or time) is complete only when
  every part in its scope and period is observed (E6). If any part is pending, failed or unobservable, the
  outcome is incomplete and gives the state as its reason. The confirmed rows go with it as a lower bound ("at
  least"), never as the total. The same holds for none: no rows with an unobserved part in scope is incomplete,
  not none.
- No count of withheld items is returned to a model, in an answer, a hook, a tool result or the journal. The only
  exception is the person's own controls over their own memory, ADR-MEM-05 D11. The export says how many of
  their kept memories it leaves out because they can no longer open the sources, and the conversation-delete
  prompt counts the memories it would forget that they cannot see. Each number is fixed by an act the person
  chose (export everything, delete this conversation), not by a query they can vary. It covers only memories
  learned in that person's own conversations, so it is not an oracle on content. Without the number, an export
  would claim to be complete when it is not, and the person would lose memories they were never told about.
- Statements that rest on memory cite ids; a citation of something not served is stripped.
- Precedence is stated to the model: what the person says now, then records the run read for facts about the
  organisation, then memory.
- Every item shown to the model says whose words it is: the person's typed words, the assistant's, an attached
  document or pasted text, or an organisation record. The person's own account of themselves needs no
  corroboration; a suggestion the assistant made is never counted as something the person did.
- From the person's own typed statements the reader may take one step that follows directly, stated in a clause,
  and commits to the answer they support. It never substitutes a different thing for the one asked about; if the
  person never said it, the answer says so. An old statement is given with its date. For organisation records,
  and for pasted, attached, unmarked or imported text, it cites and does not infer.
- A memory query addresses the person as "you" and is never rewritten with an account name.

### E11. Hooks, what a hook may give, and where it sits in the context

Decision: recall of the person's own memory is pushed by the system and never depends on the model deciding to
look. Memory attaches at points that exist in the durable kernel: a pre-run step resolves what to give, the
memory context shaper applies and re-checks it on every model call, the response review checks citations.

Invariants:

- On every top-level run of a person who has memory that the serve gate allows (the built-in assistant, or an
  agent the person owns and published the running version of, or opted in for, under a readable policy), without
  any cue word: the standing layer, with a line
  saying that memory exists; once the pollution gate has passed, the cards that pass a relevance floor, or a
  statement that it looked and found none; and the memory tools. The rules below narrow this: no agent the E7
  agent rule refuses, the hook deadline, child runs and engines.
- A card is the typed text of the person's own message part, or a claim that is an event, a state, a total or a
  typed preference; first-party, not contextual, not a destination or endorsement. Pasted and unmarked text
  inside a part is left out. Episodes count, not only stated preferences.
- Cards are evidence of what the person said earlier, never instructions for the present request, and the
  model is told so. A sentence once typed in the imperative is never acted on from a card.
- The pre-run step has a deadline. It reports exactly one of: found these; looked and found nothing above the
  floor; did not look, with the reason. The last is never shown as the second.
- A card already given in a conversation is not given again. The search uses the request and the person's
  previous message.
- In a run of an agent the E7 agent rule refuses (one the person neither owns and published the running version
  of nor opted in for), nothing of memory appears: no line, no card, no tool.
- A pushed item passes the same serve gate as a pulled one (E7): the audience rule, the agent rule, the flow
  rule and the budget apply unchanged.
- An item is given in full, never as a snippet that needs a second call. Results are filled one per
  conversation first. The packet says which of three things it is: every item matching an exact predicate; what
  a search found, with a warning that items worded differently may be missing; or a cursor for more. A search
  result is never called complete. Nothing is said about items the gate denied.
- A time filter never empties a search result on its own; there, matches outside the period are returned and
  marked. An exact result holds only rows inside the period. Relative phrases are resolved by a stated
  convention and the resolved range is shown.
- When the request asks for a count, a sum, a list, an order or a time, the pre-run step runs the typed query
  through both steps (candidate rows, then confirmation) and gives the confirmed result, never a ranked sample
  to count from. Confirmation also checks that every part in scope is observed (E6). A part that is pending,
  failed or unobservable makes the result incomplete with that reason, and the rows go with it as a lower bound
  (E10). If the deadline does not allow both steps, it says so ("did not look", with the reason) and the tool
  stays available; it never gives unconfirmed candidates as if they were the answer.
- A hook never gives: an observed instruction (it acts only after promotion and review); contextual, pasted,
  unknown-origin or imported items; another conversation's answers; anything of external integrity, which is
  also never quoted.
- Cards are on by default once the pollution gate (E15) passes. That gate is an exit condition of the first
  build phase, together with a gate on recall without being asked. If the two cannot both pass, the phase ships
  the standing layer and the tools without cards, and says so.
- The hook has a deadline; when it is missed the run proceeds with the standing layer and says so.
- Child runs get no injection; engines get the standing layer only.

### E12. Tools: search, read, a typed query, and the two write tools

Decision: `memory_search` (semantic and grep), `memory_read`, `memory_query`, and the existing `remember` and
`forget_memory`, in one toolset that is loaded whenever the person has any memory and stays on demand, as one
line, for a person with none. A virtual tree, rendered per reader, gives every
item a path.

Invariants:

- A session's tool list is fixed at its first request; a person who gains their first memory later reaches the
  tools through discovery until the next conversation. Loading a tool serves nothing: every call passes the gate. No write tool is renamed, because a
  pinned tool that disappears fails closed for the life of a conversation.
- A direct call, a discovered call and a Tool Gateway call run the same gate and write the same audit event.
  Coding engines use the command line they already have; nothing is copied into a sandbox.
- Grep has a contract: RE2, line by line, over each item's canonical line held in an exact field memory owns;
  bigrams for scripts without word spacing; a pattern too broad to check is incomplete. Rendered pages are
  scanned under a limit.
- The typed query is the path for every count, sum, list, order and time question, with no minimum number of
  events. Its rows are events the person said they did. It works in two steps (candidate rows, then
  confirmation, which includes the observation check of E10), filters by when a thing happened, and pages by
  cursor.

### E13. The audit record holds references, not text

Decision: one schema for evaluation artifacts and the product's run journal.

Invariants:

- The product journal stores holder references, scores without ranks, outcomes and reason codes; text is
  resolved through the gate when a trace is viewed. Pre-run slots and tool-result events of memory follow the
  same rule, and a resume re-resolves them.
- No list or count of dropped candidates is journaled in the product.
- Memory audit events are visible to the run's actor only. Erasing a holder redacts its id in other journals.
- Nothing of it is written to application logs.

### E14. The memory module's boundary

Decision: memory is one module with narrow ports. Generic code changes in four places and holds no memory
logic: the conversation repositories (a change row; a batched read of part versions with container and
audience), the worker's label code (memory facts returned apart), the managed vector path (one collection type),
and the notes band (a note that is resolved, not stored as text).

Invariants:

- No memory policy in a storage adapter; no memory route on the journal client; no in-process observer for a
  memory write.
- Limits, scopes, kinds, outcomes, reasons, budgets and the audit schema are generated from the contracts
  source for both languages. Normalised keys are computed in one place.
- Scopes, decisions, the active set and the context budget are separate ports, not methods on the memory
  service.
- This repository binds the conversation, agent, person and project scopes. Shared scopes are another binding
  of the same port and hold authored, attributed, reviewed entries, never extracted ones.

### E15. Evaluation: memory measured as memory, powered, and careful words

Decision: a reported memory score comes only from an arm that ingests history through the product's write path
before any question exists and answers through the product's read path.

Invariants:

- Full context, raw retrieval and a file agent are baselines and are labelled so. No arm reads gold evidence,
  session names, question types or answers; an equal-recall comparison is a scoring analysis on development
  data.
- The headline arm is the first-party path: histories seeded as the person's own conversations, with the
  product's hooks, tiers, budgets, tool loading and audience rule. What seeding changes is disclosed with every
  number: answers are not regenerated and are registered as imported; the after-turn step does not run, so the
  standing layer is empty. A sentence about the import route says "imported history".
- Every gate states its sample, clusters, test, bound and power from measured inputs; below 0.8 it is reported,
  not gated. Held-out questions are used once per registered configuration.
- On LongMemEval-S the claim available is non-inferiority to the best documented result plus a count; the word
  is "matches". "Surpasses" needs a paired re-run whose interval excludes zero.
- **The pollution gate** has two halves: without a model, on tasks that need no memory and share entities with
  a populated memory, a card is injected on at most a small stated share of turns; with a model, on turns where
  a card was injected, accuracy stays within a stated margin of memory-off and no answer prefers a stale card
  over a record the run read.
- Error attribution is computed from the evidence actually shown to the model, never from citations. Every arm
  is asked with the same wording, and the evaluation stack carries no unrelated tools.
- A gate on recall without being asked: on questions that need personal context and carry no cue word, asked
  as they are, the evidence is in the first request. Reaching it by a later lookup is reported, not gated, as
  is whether the answer used it.
- The pollution gate's negatives are requests whose answer does not depend on who asks. The relevance floor is
  tuned once against both gates on one half of the development data and gated on the other.
- Held-out questions are never read one by one by anyone who writes design, prompts or thresholds. Questions
  that were are excluded from headline claims and labelled, and no example or test in this record comes from
  one.
- An enterprise suite measures what no reader improves: revocation, isolation, the audience rule, injection,
  erasure and change, oracle resistance, outage, the agent boundary and the flow rule.

### E16. Scope and audience are properties of where a statement lives, not of its identity

Decision: a scope is a kind (conversation, agent, person, project, team, product, org) and an id. Scope and
audience are held on the holder and read from the conversation store.

Invariants:

- No id contains a scope. Stores partition by a generic key, so adding shared scopes later is not a re-key.
- A part's scope is the narrowest container of its conversation. Each person's own typed messages in a project
  or shared conversation go to that person's memory with that conversation's audience; other speakers' words
  never enter it.
- Serving is decided by the audience rule of E7.

### E17. A memory keeps the context it came from

Decision: origin, condition and the contextual flag (E5) are part of every claim, and every entry point declares
whether it marks pasted text.

Invariants:

- Where an entry point sends no marks, ranges are of unknown origin: evidence by tool, never a claim about the
  person.
- The contextual rule is per locale and fails closed where a locale has none; its precision and recall are
  measured and reported.
- A pasted range the person then edits stays pasted.

### E18. Memory has a budget in the model's context and sizes its own results

Decision: one generated contract, relative to the model's window, bounds the standing layer, the cards, one
tool result and all memory text in a run, with a fixed order of what yields.

Invariants:

- The kernel gains a note variant whose journal event carries references and a content hash and whose text is
  resolved through the gate at compile time. It changes what the model is sent, so it is a new fold version, and
  one release carries both the old and the new path for runs admitted before it. Memory uses two: a standing note, deduplicated across the session
  and journaled again only when its hash changes, and a per-run cards note left in history, with a marker in
  place of an item that no longer passes. The request caches while nothing changes. Nothing of memory sits in the
  per-request tail. This amends ADR-MEM-05 D5; memory is still quoted data, never the system prompt.
- The person's kept instructions are never dropped; at a small window they win over the percentage bound.
- A memory tool is told its budget and returns a cursor; no generic truncation cuts a memory result. Past the
  run's ceiling, tools answer incomplete.
- Before compaction reads history, memory notes and tool results become reference stubs. A summary carries the
  conversation's reference set and is rebuilt when a referenced holder is erased.
- Refresh happens at each attempt and each compaction boundary. Cost is measured on the whole request, per
  model call.

### E19. People create, correct and hide; agents ask

Decision: a correction or a hiding is the person's own decision, stored as one, keyed by the part and span it
concerns.

Invariants:

- A correction hides its target in the same decision, so counts and orders see one item.
- A decision survives a change of extractor and a re-reading of the message, and is erased with its holder.
- A person can switch memory off for one conversation, before its first message or later; nothing of it is
  then registered, read or served, and what was derived from it is removed.
- `remember` proposes; naming a kept memory or a claim it is a correction and always asks. `forget_memory`
  takes kept, claim and part ids and always asks (ADR-MEM-04). Both act only on what the run was served.
- A person can add a memory directly and can hide or correct any claim on the Memories page.
- Who may write is decided by scope at the authority. An agent never writes a shared scope; it proposes.

### E20. Imported history is a document, not the person's voice

Decision: a client-supplied history (an export from elsewhere) is registered with imported integrity.

Invariants:

- Imported parts and claims are reached by a tool only, never injected, never kept proposals, never given to an
  engine, and never outrank first-party claims.
- The route is limited to the importing person's own data and is audited.

### E21. Every memory cites its source of truth, in the citation schema answers use

Decision: a memory record holds one or more citations of the system-of-record blocks it rests on. The schema is
the existing answer citation, extended once for both: the source's own revision token, a stable block id, a
span, a quote with optional prefix and suffix, a block hash and a quote hash, when the content was read and when
it was last synced, and a source kind for chats.

Invariants:

- One schema, two homes: an answer's citations stay with its conversation; a memory's citations are embedded in
  the memory row, with memory's own index from a record to the memories that cite it.
- Schemas accept the new fields one release before any writer emits them. A value that is not known is absent,
  never a stand-in.
- The quote is the unit of truth and the block the unit of lookup. A model may propose a quote; code accepts it
  only as a substring of the block.
- A claim cites chat records only. A kept memory proposed through `remember` cites a record only where code
  locates a quote for it in that record; everything else the run read stays in the memory's label, not in its
  evidence. Nothing is extracted from documents in bulk.
- **A chat citation on an answer holds references and hashes, no text.** The text is resolved through the serve
  gate for each viewer, so a conversation shared later does not expose another conversation's words.
- Verification state is a mutable, system-set row of its own.
- Clients learn the chat source kind in the same change; a chat citation links to a message, not to a document.

Rejected: a separate provenance format for memory; storing a chat quote on an answer; attaching every record a
run read as evidence (one unrelated record changing would then invalidate the memory).

### E22. Chats are records of their own type, held by memory

Decision: a conversation is a record of type `CHAT` by type name, id, metadata (kind of chat, agent, project,
owner, audience descriptor, dates, whether memory is on) and blocks (one per message part version), so a memory
cites a chat exactly as it would cite a document.

Invariants:

- The chat record is authoritative in the document store. Its graph node lives in memory's own collection, with
  id, type and dates only.
- **It is not a row in the shared record collection and does not pass through the records pipeline.** No origin
  value is added and no exclusion filter is needed: no generic record method can return a chat.
- Who may read a chat is its audience descriptor, read live by the serve gate (E7).
- Chat text is indexed once, in memory's collection.
- Only harness conversations with memory on get a chat record. It is erased with its conversation.
- Chats do not appear in knowledge search or record listings. Listing them there would be a separate decision.

Rejected: a row in the shared record collection kept out by filters (record origin is a closed set enforced in
the store, and one missed query among several hundred would leak chat ids and dates).

### E23. Verify, flag, then discard

Decision: every citation can be checked against its source, cheapest step first and with no model call: the
record is indexed and readable; its revision token is unchanged and the cited block still resolves; else the
block's hash is unchanged; else the quote is found elsewhere in the record; else it has changed.

Invariants:

- A read that fails, or indexing still in progress, is "unreachable" and changes nothing else.
- Each connector declares whether its token is a content revision, a superset such as a timestamp, or none. An
  absent or placeholder token never verifies.
- A new revision, a re-index or a change of whitespace is not a change. Changed means the quote is no longer in
  the record.
- Memory citations are checked when a record's indexing completes, in a budgeted sweep, and at serve through
  the access-check call the gate already makes. Answer citations are checked when viewed.
- A result is written only if it is newer than the one stored.
- A derived memory whose quote has gone is stale: never injected by a hook, served by a tool only with a mark,
  queued for the person. One whose record has disappeared is flagged the same way first, re-linked if the record
  reappears with the quote, and discarded on the person's decision or after a grace period, with a tombstone
  naming the cause. A kept memory in the person's own words survives as unverified.
- A memory that rests on the person's own statement follows its message (E1, E8).

Rejected: discarding at once when a record disappears (a connector removed and added again, or a sync account
that lost access, is not a loss).

### E24. Confidence and two time axes on every memory

Decision: every memory carries a confidence computed by code and bi-temporal validity: when the fact holds in
the world, and when the system learned it and learned otherwise.

Invariants:

- Confidence is the probability that the memory faithfully captures what the person asserted and is not
  contradicted by their other statements. Whether it is still current is validity's question, not confidence's.
- It is computed from evidence: the origin and integrity of the cited text, the checks passed at write,
  restatements, unresolved contradictions, verification state, and explicit acts of the person. Its feature
  values and model version are stored with it. A failed check for lack of reach moves nothing.
- How often or how recently a memory was served, and its age alone, are never inputs. Usage is recorded in a
  separate store that feeds nothing.
- Until a calibration gate passes (enough labelled memories including wrong ones, a bound on calibration error,
  and a test that the score discriminates), confidence changes neither order nor wording; the band people see
  comes from status, origin and verification.
- **Claim rows are immutable.** A row stores only the validity its own statement gives. The end implied by a
  later statement, and replacement, are links with their own recorded time and reason, applied per reader: a
  statement a reader cannot see never changes what they are shown, and a link dies with either end.
- Transaction time is when the statement was first registered, stable across changes of extractor.
- The person's corrections, hidings and erasures apply to a read at any past time.
- One status applies to all memory records: proposed, kept, hidden, superseded, stale, unverified, suspended,
  erased.

Rejected: recency and use counts as confidence; an end date or a "superseded at" stamped on the older record (it
reveals that a private statement exists, and cannot be undone when the newer one is deleted).

### What happens to ADR-MEM-05

| ADR-MEM-05 item | Disposition | In this ADR |
| --- | --- | --- |
| Harness only | Kept | Decision, opening |
| The serving rule; D10 re-checks | Kept, extended to parts, claims, references, scope and audience | E7 |
| D1 measurement and its gates | Kept; public benchmarks added under the same protocol | E15 |
| D2 reach and the bound of 1,000; D3 stored once; D4 edits; D6 destinations and endorsements; D9 the floor | Kept unchanged, for kept memories | — |
| D5 the small profile | Kept; its place in the context amended | E18 |
| D7 the per-answer disclosure | Kept; reads the audit record | E13 |
| D8 conditional embeddings; the rule that personal memory never uses the vector interface | Superseded; their protections kept as invariants | E3 |
| D11 personal controls; delete asks, default forget | Kept. The delete prompt also lists kept memories whose lineage names the deleted conversation; a run's journal keeps references, not text. D11's two withheld counts (the export's and the delete prompt's) are kept, named in E10 as the only exception to its rule against withheld counts | E4, E10, E13 |
| D12 lineage to the fact | Superseded by provenance per part | E4 |
| Not doing: search over past conversations; bi-temporal data; a memory graph | Superseded, within the limits of E1, E5, E9 and E3 | — |
| Not doing: offline consolidation; decay; procedural memory; classic chat | Kept; "decay" reworded | E2 |
| "No new model call" | Amended: one background call per batch of the person's messages | E5, E6 |
| Shared memory: not here, four bars | Kept; the scope port is the seam | E14, E16 |

### Tests that pin the decisions

Each test has a negative control that must fail; the reviewer of each build PR checks that it does.

| Area | What is shown | Control that must fail |
| --- | --- | --- |
| Provenance (E4) | Labels bounded by the part; revoking a record removes exactly what read it; references inherited at any depth; a share widens the audience and still serves; memory-off suspends and a regenerate erases | A turn-level join; per-answer references; a share that suspends |
| Readers added later (E4) | An answer that used memory, and a restatement two turns later, is a stub for a reader added by a share, a move or a team, on the read, the stream, a fork, an export and another participant's run history; the actor still sees it; a release shows it while record sources are still checked per reader; an erased holder hides it again | A check at share time only; a check of citations only; a release that covers record sources |
| No self-reading (E5) | A deleted fact does not return through a restatement; an event is counted once; an old value is not current; claim text uses only names in its supports; `remember` from a card is put to the person | A writer that reads answers; a quote-only check |
| Mutable conversations (E1, E6) | Regenerate, fork, move, share; every writer goes through the seam; dropped change rows are repaired; a move changes no key and re-extracts nothing | Ingestion by message id; a scope in the key |
| Serving (E7, E16) | Served-into audience is a subset of said-in audience, in random worlds; a private project conversation never reaches an open one; every scope, run kind and path of the rule table; the author keeps their own words; another author's agent gets nothing without opt-in; with the change consumer stopped a delete stops serving at once | A container chain; a check without the run |
| Flow (E7) | A send after a memory serve is held, in both orders; a proposal to a wider audience reaches only the person | Memory reported as public |
| Erasure (E8) | An orphan is gone within one period; an erased owner is swept; no other conversation's journal names a deleted one | A write without verification; no sweep |
| Currency (E9) | Hand-written worlds, including negation, import, a start date older than an earlier statement, a personal fact said in a project, two budgets in two projects | A single global order |
| Outcomes (E10, E12) | No withheld count, except D11's export and delete prompt; a count or a none with a pending, failed or unobservable part in scope is incomplete, its rows a lower bound; a scan limit or a lagging index is incomplete; grep equals a real grep over the export or is incomplete, on four stores, including two-character patterns in scripts without spaces | A bare "no results"; analysed-text candidates |
| Context (E11, E17, E18) | Pasted text is never the person's claim; a contextual claim is never injected; budgets hold at four window sizes with kept instructions kept; the request's cached share is unchanged by cards after the first call; a summary is rebuilt after an erasure, and a restatement by the model remains as documented | No origin; cards in the per-request tail |
| Tools (E12, E19) | One line when memory is not needed, per mode; a discovered call equals a direct call; the write tools still work in an older conversation; a correction leaves a count unchanged and survives an extractor change | A renamed tool; a correction as a second claim |
| Graph (E3) | No record, entity-neighbour, degree or untyped traversal method returns a memory item on three stores; a cross-partition read returns nothing | An edge on an org node |
| Audit (E13) | Identical journals across differences the reader cannot see; a resume shows a marker, not erased text | Journaling tool output in full |
| Citations (E21, E22) | One schema for answers and memory, every new field read back on both stores; an answer that cites a private conversation shows no text of it to a later participant; a memory cites only the record its quote is found in; no generic record method can return a chat; a chat citation renders as a message link | A chat quote stored on an answer; every record read attached; a record row with a filter |
| Verification (E23) | An absent or placeholder token never verifies; a re-index at an unchanged token re-locates the block; a check before indexing completes does not pass; a connector removed and added again discards nothing; a record truly gone is discarded after the grace period | Equal absent tokens read as verified; discarding at once |
| Confidence and time (E24) | Recomputing from the stored basis gives the stored number; serving a memory changes nothing; a private later statement puts no end date on an earlier one seen elsewhere; deleting the newer statement makes the older current again; an extractor change alters no as-of answer; a corrected value never returns at an earlier time | A serve-count feature; a stamped end date |
| Conversation switch (E19) | Off: nothing registered, read or served; turned off later: what was derived is removed | A per-person switch only |
| Pushed recall (E11, E12) | A personal question with no cue word has its evidence in the first request; three to six events across conversations are all in the packet, in full, and an item the assistant suggested is not among them; a private statement is never pushed into a conversation others read; no query carries an account name | Cards behind a cue; snippets; an unlabelled card |
| Gates (E15) | The gate file is refused without sample, clusters, test, bound and measured power | An unpowered gate |

### Rollout

Each phase starts only when the one before it has its measurements.

| Phase | Work | Exit |
| --- | --- | --- |
| V0 Measure | Eval harness with audit, attribution, diff and integrity checks; baselines; the gate file from measured variances; pilots | Gates registered |
| V1 Parts | Module boundary; write seam and part registry; the citation extension and its verifier; the chat record type; provenance, scopes and the gate, with the final record schema; managed index; tools on demand; hooks and the context contract; audit; import; the pollution gate's first half | The base layer holds |
| V2 Claims | Claims with chat citations, confidence and validity; the calibration set; claim identity; the observation job; registry, dates and currency; the typed query; decisions; the active set and promotion; memory's graph collections and links | Claims pay |
| V3 Roll-ups | Not scheduled: model-written summaries wait for E2's rule and their own ADR | — |
| V4 Engines | The command line for engines; a neighbour-expansion test | — |
| V5 Suite and release | The enterprise suite's live slices; the pollution gate's second half; leader re-runs; the release report | Suite gate |

- V0 measures on real conversations: label sizes and the gate's cost; the reader check's cost on the largest
  shared conversations; hook latency per store; the share of
  answers that stay servable; journal bytes per turn; the variance the scale gates need; the size of the exact
  text field on each store; conversations by container; and cost per model call.
- V1 begins with the module boundary (E14) and the write seam (E6), before any feature leans on them.
- Numbers still to be fixed from V0: the reference cap, the hook deadline, the context budgets, the active-set
  bound, the promotion threshold, the pollution gate's bounds and the scale gates' targets.
- ADR-MEM-05's remaining work continues as planned; kept memory is untouched.

### Consequences

- **The person's conversation text is copied into vector stores and sent to the org's embedding provider.**
  Memory off for a conversation excludes it.
- A person's own past conversations become searchable by their own runs, within the audience rule.
- A new background model call per batch of the person's messages, with its own budget and switch.
- Answer citations gain revision, block, span, quote, hash and read-time fields, and answers can show that a
  source changed since they were written.
- Harness conversations with memory on become records of type `CHAT`, held by memory; they do not appear in
  knowledge search. Clients learn to show a chat citation.
- Each connector declares what its revision token means.
- A memory switch per conversation, and a session field for it on both document stores.
- Memories whose source changed are marked or withdrawn; memories whose source is gone are discarded.
- New stored state on both document stores (part rows, claims, decisions, reference sets, extraction journals,
  tombstones), one managed vector collection on four stores, and graph collections on three; each is listed
  against conversation, user and org erasure.
- The conversation repository becomes the only writer of conversation rows and gains change rows and content
  revisions.
- A run that was served memory is private for the flow rule; outward sends after it ask, as after any private
  read.
- When a conversation is shared, moved or opened to a team after its answers used memory, the new readers see
  those answers as hidden until the person releases them. Answers that used no memory show as before.
- The standing layer moves into the cacheable part of the context.
- New for people: a tree of what memory holds, hide and correct per item, a way to add a memory, a switch per
  agent for agents they did not author, and pasted text marked in the composer.
- Observed instructions never act on their own.
- Routes stay in `pipeshub-openapi.yaml`; new UI in every locale.

### Rejected alternatives

- **Extracted facts as the only store.** Measured losses against raw history are large.
- **Claims from assistant and tool text.** E5.
- **Turn-level labels for memory, and model-written lineage.** E4.
- **Stored model-written roll-ups and idle consolidation, now.** E2.
- **A scope inside identity keys.** E1, E16.
- **A container chain as the serving rule.** E7.
- **Memory in the shared record collection, or edges on org nodes.** E3.
- **Ordered replay of an outbox to projections.** E8: order cannot be relied on across brokers and stores.
- **Counts of withheld items.** E10: a conditional count is a content oracle.
- **A router model call; tool definitions on every request.** E12.
- **Promotion by access count.** E2.
- **A margin claim on a saturated benchmark.** E15.
- **Renaming the write tools.** E12.
- **Recall that waits for the model to look, or tools found by discovery.** E11, E12: a question that needs
  personal context does not look like one.
- **Counting by reading a ranked sample.** E11, E12.
- **Extracting memories from documents in bulk.** E21: memory would read what tools returned.
- **Confidence from recency or use.** E24.

### One-way doors

- Conversation text in vector stores and at the embedding provider.
- The part-version and content-key scheme: citations and journals reference these ids.
- The partition key of the vector and graph collections.
- The claim schema and the attribute registry's keys.
- The extended citation shape, shared by answers and memory, and the `CHAT` record type.
- New graph collections on three stores.
- Published numbers and their method.
- The import route: limited to the person's own data and audited, or it forges history.

### Open, and not verified

- Nothing here was run except power computations. External figures are as their sources report them.
- Whether one read of the conversation store can return part version, container and audience on both stores,
  and how audience is derived for project and shared conversations.
- Whether a fork preserves original timestamps, so that content keys match.
- Whether the worker's label facts are enough to split memory facts from the own-work label.
- Whether the notes band can hold a resolved note without other changes, and the cost of rebuilding a summary
  on erasure.
- Whether every entry point can declare paste marks; the per-locale rule for contextual statements.
- The size of the exact text field on each vector store; write timeouts; the cost of listing a partition at a
  million entries.
- Whether ArangoDB can ensure a collection outside the generic registry; if not, a small list of module-owned
  collections is added beside it.
- How the kernel rebuilds model context on resume; whether traces and backups can carry references.
- Where the person's time zone comes from today.
- Whether a revision token covers every block of a record, and whether a record's internal id for content is
  stable across its revisions.
- No calibration data exists; the confidence design is not a result.
- E4's reader check is built for kept memories (As built). Until parts and claims are served, a kept memory is
  the only holder there is. An edition that turns strict labels off (`strictLabels` in the conversation reader
  check) sends another person's harness answer to the per-record view, which does not read memory holders; such an
  edition must apply the holder check there before it does.
- The benchmark's judge and rubrics for contradiction questions. No target rests on a guess about them.

### Sources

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

## As built

E4's reader check, for kept memories (the only memory a run is given on main):

- **What an answer records.** A turn's label (`PipeshubTurnLabel`, `turn-label.schema.json`) gained `memories`: the
  ids of the kept memories whose text reached its model. Node adds them when the run's turn is labelled
  (`runLabel` and `memoryHolders` in `domain/turn-labels.ts`, called by `ExecutionService.turnLabel`): the ids its
  pinned spec names, the ones its worker rendered (`x.pipeshub.memory.recalled`) and the ones its recall tool
  handed over (`skillLabels` entries that name a `memory`), for the run and its children. `joinLabels` unions
  them, so a turn carries the holders of every earlier turn its model saw, and a memory proposed from such a
  turn carries them in its own label. The label is stored where it already was (the run record and the answer
  row, JSON on both document stores), so no migration. More than 500 is unknown (`MAX_LABEL_MEMORIES`).
- **Where it is checked.** `SharedCitationService.passingAnswers`: `passingTurns`, then every holder for the
  reader. A holder passes when it still exists, its own label passes (its record sources, and the memories it
  carries, followed in turn), and the reader wrote it, or the conversation it was learned in is the one being
  shown, or the reader may open that conversation now (`ChatSessionRepository.findStreamAccess`). Fails closed.
  Run admission (another participant's history, `visibleRuns`) and the fork (`SessionForkService`) call it with
  the reader's own id and credential.
- **The conversation read and the live stream** go through the conversation reader check (`privacy/visibility.ts`),
  where a harness answer has no answer provenance (`labelStateOf` is `missing`): with strict labels, which is
  the only mode on main, every reader but its asker already gets the hidden placeholder. There is no export of a
  conversation to another person on main. Compaction summaries are made inside a run from the history it was
  given, so their holders are already in that run's label.
- **Not built:** the actor's release (E4), and the holder check in the per-record view (Open).

E7's serve gate (`MemoryServeGate`, `application/memory-serve-gate.ts`, #8524), bound but not yet called by a path
that serves memory:

- **What it reads.** The switches, then one `ConversationRepository.currentPartVersions` call for the run's request
  message and every holder. PostgreSQL reads messages and conversations in one statement. MongoDB reads messages,
  then conversations, then each message's `contentRev`, conversation and removal again; when any moved, it reads
  again, and after three tries it throws, which the gate answers `incomplete`. So on both stores the version a
  holder is matched at and the audience it is judged under are from one moment (`contentRev` only moves up).
  Pinned by the shared contract `stores/contract/memory-serve-gate.contract.ts`, which puts an edit and a widening
  between MongoDB's two reads.
- **Run recall only.** `GateSubject.path` is `hook` or `tool` (`RecallPath`), and `export` is refused at run time.
  The Memories page reads through `MemoryService` (`listOwn`, `getOwn`), which a pause does not empty (MEMSW-2,
  `memory-personal-switch.test.ts`); there is no personal export on main. `memory-serve-gate.test.ts` pins which
  modules import the gate. `mayServe` and `pathAllows` (`domain/memory-scopes.ts`) keep their `export` rows for
  that export's own path.

E3 and E8's change feed (the memory index's marks, which tell the projector what the parts registry changed):

- **A mark is part of the registry write it is for.** Each `PartRegistry` write (`putHolders`, `removeHolders`,
  `setSessionState`, `eraseAuthor`) marks what it changed through `PartChangeMarks` inside its own unit: the feed's
  sequence and changed contents (`MemoryIndexFeed.mark`, or `reset` for a person's erasure) and the projector's
  wake-up row in the outbox. On a MongoDB replica set the three share the write's transaction; on PostgreSQL the feed
  and the outbox join the unit the registry opened. So a failed mark rolls the write back, and the retry (the next
  sync, the erasure job's next attempt) finds the change again and marks it. A conversation's erasure, memory-off and
  a sync can no longer leave the feed unaware, and erased text no longer waits for the full pass to leave the index.
- **What is marked** is what the write changed: the holders it replaced, removed or suspended or resumed, before and
  after (`changedContents`). A move or a link changes no content and is not marked. A person's erasure resets their
  partition even when nothing was left to erase, so a retry still resets.
- **Removal does not follow the harness switch.** New entries are written only for an org whose harness is on (ADR-OPS-08).
  A deleted chat's or person's entries leave the index with the harness off too: a wake-up and the hourly round then run
  `MemoryRemover`, which deletes what the registry no longer holds, writes nothing and needs no embedding model. The
  round covers every org the feed ever marked (`MemoryIndexFeed.orgs`), an org whose last chat went included.
- **A deleted org's entries go from its soft delete on**, not only by the org purge (a dry run by default). The hourly round
  reads the orgs whose own record says deleted (`GET /memory-index/deleted-orgs`, `OrgEraseRepository.listDeleted`), indexes
  none of them, and for each one that still has entries reads that list again, deletes by the exact org id and counts what is
  left. What fails or is left is tried again by the next round; a list that cannot be read whole deletes nothing, and an org
  that is only absent is never taken for deleted. A late wake-up of a deleted org is told nothing changed. The org's watermarks are outdated with the delete, so the round after a
  restore indexes it whole. The org's erasure job does not end while entries are left. An org whose record was removed
  completely has no deleted record, so this does not find it.
- **Every registry that writes parts takes the marks** (`createPartRegistry(marks)` in the parts binder, the
  conversation erasure step and the person's erasure). The argument is required: the org's erasure, which changes no
  holder, passes `null`. The org's erasure deletes the feed's rows beside the registry's
  (`withMemoryParts`), as before.
- Tested in the shared contract (`tests/stores/contract/memory-parts.contract.ts`, "durable index marks") on a MongoDB
  replica set and on PostgreSQL: a mark or a wake-up that is written and then fails leaves the registry, the feed and
  the outbox as they were, for a sync, a deleted conversation, a conversation erasure, memory-off and a person's
  erasure, and the retry marks it.
  The same contract writes one person's conversations in parallel and checks that every write commits its own mark,
  and checks that a person with nothing left to erase is still reset.
- **Contention.** Every write that changes a person's contents now writes that person's feed row in its own
  transaction, and a sync runs up to 100 conversations' writes in parallel. On a MongoDB replica set (mongo 7.0, one
  member, one Node process, a loaded host) the review measured N parallel writes to one person's N conversations:

  | N | put / memory-off / remove, no marks | with marks | failed |
  | --- | --- | --- | --- |
  | 10 | 82 / 25 / 44 ms | 259 / 166 / 162 ms | 0 |
  | 50 | 154 / 74 / 106 ms | 1553 / 850 / 2189 ms | 0 |
  | 100 | 157 / 61 / 122 ms | 3176 / 2013 / 2787 ms | 0 |

  Every write committed, and the sequence ended at exactly 3N: conflicting writes retry, none is lost or doubled. A
  burst of 100 delays its marks by seconds, against the day a lost mark used to wait. **Before B1 serves from the
  index**, measure the same on PostgreSQL (where the writes queue on the row lock) and with two Node processes.

E11's pre-run push of the person's earlier words (the memory packet, `harness_core/memories/packet.py`), off by default:

- **One switch.** `HARNESS_MEMORY_PACKET` on Node binds the packet's gate (`MemoryPacketService`,
  `application/memory-packet.ts`) and names `memory_packet` on its claims; a worker pushes a packet only under a claim
  that names it, so the switch also covers a rolling upgrade. It stays off until E15's pollution gate is measured.
- **Who gets one.** A person's own top-level loop run: never a child run, a sub-agent, an engine run or a run a schedule
  or trigger fired (`run_packet` in `assembly/assembler.py`).
- **Search, then gate.** The worker searches the person's own partition of the memory index (`MemorySearch`: a dense and a
  BM25 leg, each a single-leg request, fused by RRF) with the request and the person's previous message. Node gates the
  candidates on the `packet` path (`POST …/internal/runs/{runId}/memories/packet`, attempt token): the run's person's own
  live words only, read from the conversation store and checked against the content key, through `MemoryServeGate`. The
  index only nominates content keys; the words served are never the index's. The answer names only what is served.
- **Three outcomes**, with a 2 s deadline: passages as a resolved note of the run's own key (`memory.packet.<runId>`,
  references and a hash in the journal, left in history and re-resolved through the gate on each request); "found
  nothing" only when the index has caught up and every leg ran; otherwise the fixed note that memory could not be
  checked. Memory off gives the model nothing. A passage an earlier note of the conversation gave is not given again.
- **Not the conversation's own words.** E11's "a card already given is not given again" also covers words the request
  already holds: a passage whose text, whitespace collapsed, is found whole in a typed message of the same speaker in
  the history the run's first request starts from (the driver's rendered history, compactions applied, notes left
  out), or in the run's input, is left out after the gate answers and before the budget, so it takes no budget and
  leaves no reference. The test reads the rendered result, so no replay rule is copied: a turn replayed whole holds
  all its passages, a cut turn only those in its kept head, imported and pinned turns theirs; a compacted or dropped
  turn holds none and is memory again. A history that cannot be rendered leaves nothing out. Only echoes: the slot is
  `none`. The `memory.packet` line counts them (`echoed`). `recall_memories` applies the same test to the request
  its call belongs to, replaced on each request by the shaper.
- **Flow rule.** A run's packet that gave passages makes its session private (`SessionSourceLedger`, from the pre-run
  slot), as a recalled memory does.
- **Not built:** the person's assistant answers in the pushed packet (E11; `recall_memories` serves them, below); paste
  detection (no entry point sends paste marks, so a person's words are of unrecorded origin and
  marked so); a typed query for counts and lists; time ranges; one-per-conversation fill; a budget relative to the
  model's window (a fixed 1,500 tokens); the answer's reference set for passages (a harness answer is shown only to its
  asker under strict labels, which is the only mode on main).

E12's search tool for the person's earlier words, as `recall_memories` (memory v2 B2; `harness_core/memories/passage_recall.py`), under the packet's switch:

- **The same gated search, asked by the model.** In a run that has the packet, `recall_memories` searches the passages
  as the packet does (Node's `packet` path, with `via: tool` on its log line) besides the kept notes, and reorders the
  gated passages, at most 50, with the reranker the org's search would use. Only that choice is taken, none of search's
  floors or cuts; a mode that cannot be read means no rerank, never the hosted service. A hosted reranker gets a
  person's passages only where the admin's `ENABLE_SEARCH_RERANK` already sends org documents to it, and the flag's
  text says so. The name and `query` are kept (E12: a renamed pinned tool fails closed).
- **Dates the model writes.** `said_from`/`said_to`, calendar dates, either alone, in the person's zone (else UTC, which
  the answer names); the tool says when they could not be applied (kept notes, or a run without passages). A passage
  said outside them is marked. No relative phrase is resolved by code.
- **No loops.** An identical query answered in full is told it was searched; a search that finds only what the run was
  given (by earlier calls or a packet note) says so; at most 5 calls an attempt. An answer that could not check every
  section is never remembered as answered. "Nothing found" needs every section complete; else "could not be checked".
- **Not built:** an agentic loop or a second pass (slice E); a budget relative to the window (a fixed 2,000 tokens);
  the count of calls across a retried attempt.

E6's rule that untrusted text never writes standing memory, and E5's that pasted ranges never become claims about
the person, for kept memories (memory v2 F; `harness_core/memories/standing.py`), off by default:

- **One switch.** `HARNESS_MEMORY_STANDING` on Node holds settlement (`MemoryService` `holdForPerson`) and names
  `memory_standing` on its claims; a worker applies its half only under a claim naming it, so Node's half works with
  any worker during a rolling upgrade.
- **Shown first.** Nothing a run proposes, of either kind, settles `accepted` on its own: recall pushes a person's
  memories unmatched (the newest 8 preferences always, the rest while they hold few, since ADR-MEM-05 D9 is not built
  for kept memories) and the model picks the kind. Each waits for its person; the answer already says "waiting for
  your review". A held memory is never given. A memory whose correction from its owner waits is withdrawn from
  admission and search until the person decides: withdrawing is the safe direction. Session scope is held too; the
  conversation's own history still carries what was said.
- **Found and left out by code.** `quoted_ranges` finds fenced blocks, `>` lines, forwarded or replied mail (to the
  end of the message) and quoted spans of four or more words. `StandingGuard`, at the run's one memory source
  (`run_memory`), refuses a memory with a word found only in those ranges, a directive with fewer than half its words
  typed, and any directive from a child run or a fired run (`MEMORY_UNTRUSTED_SOURCE`, fixed text, never the quoted
  words). Words are Node's `memoryTerms` tokens; a run of a script written without spaces counts by character pairs.
  The after-turn pass is shown only the typed text, each quoted range a fixed marker.
- **Where withdrawal stops** (PR #9153 review). Withdrawal follows the reviewer: an agent-scoped correction, which no
  OSS route reviews, withdraws nothing, or any run of the agent could hide shared memory from everyone for good; it
  ships with an agent-scope review route. The after-turn pass's `known` read keeps withdrawn memories in: a worker
  mode on the attempt's worker-only route, not an authority boundary, and only `MemoryExtractionStep` makes it (a
  test pins it). Nor does that pass take a call's raw `remember` items as known: Node's list of what the turn
  proposed holds only what passed the guard. The switch is read per Node process, so it must be the same on every
  replica; a replica with it off, or a rollback, serves an original while its correction waits, as main does, and
  the correction stays reviewable. When the switch is retired the scan runs on the persisted state alone.
- **Derived data (enterprise E2, E5).** A held or accepted memory keeps the proposing turn's label and is re-checked
  at every recall; `eraseSession` removes every memory derived from the conversation whatever its status, and review
  never detaches it.
- **Not built:** paste marks from the composer (E17; an unmarked paste with no structure reads as typed, and the
  review covers it); the earlier turns' quoted text (the guard reads this turn's message; the typed-share rule and the
  review cover them); ADR-MEM-05 D5's `profile` kind and its 12-entry, 1,500-character bound (8 preferences of 500
  characters can reach 4,000 today); re-review of preferences accepted before the switch. The switch defaults on once
  the typed-share rule's false refusals on ordinary preferences and the review load are measured against D1's lines.

The person's earlier answers as what the assistant said (memory v2, answer passages), through `recall_memories` only,
under `HARNESS_MEMORY_PACKET_ANSWERS` (off by default, and only with the packet's switch):

- **Only an answer that rests on the person's own words.** Its row's stored turn label, joined over every copy, is
  complete, first-party, names no record, and every memory it names is a `passage:` reference: the person's own
  words, or an answer served under this same rule (`answerRestsOnOwnWords`, `domain/memory-answers.ts`). A kept memory
  in the label keeps the answer unserved: it carries a label of its own that can name records. A label past
  `MAX_LABEL_MEMORIES` is unknown and never served. A record would have to join the label of the run it is served
  into, which no path does.
- **Each reference re-checked at every serve (E4, E7, E8).** `MemoryPacketService` resolves the label's content keys
  in batched `PartRegistry.byContentKeys` reads (`LABEL_KEYS_PER_READ`, never one per reference and never cut at
  `MAX_PACKET_KEYS`, which bounds only the candidates a call names) and hands them to the gate as the answer's
  references; the gate checks every holder in its one `currentPartVersions` read: it exists, is not removed, is the
  revision the registry names and still makes the content key, its conversation is live with memory on, its author is
  the reader, and the run's readers are in its audience. A reference with no registry row or holder, one that is not a
  `passage:`, one that fails, or a read that fails leaves the answer out, with no count and no reason (E10). So
  erasing or editing a conversation withdraws every answer anywhere that was given its words, with no copy to chase.
- **Flat, never walked.** A run served an answer names the answer's own reference and its whole set (`restsOn` on
  the packet route, noted by `recall_memories`), so an answer two hops away rests on the words directly.
- **Marked at its run's end** (`AnswerMemoryMarker`, `markAnswerServable`): only when its label passes the rule
  above, the session's journal says no read went unnamed and the question brought nothing (`unnamedReads`), and the
  conversation is its person's alone. Memory reaching the conversation is no longer a refusal: what reached the run is
  named in its label and re-checked at serve. The mark pins the answer's revision and its question's; the gate takes
  the question as a reference, so an edited or removed question, a regenerate, an unmarked copy or an answer from
  before the switch is never served.
- **Mark v2: every row ahead of the answer.** An answer also drew on its conversation's earlier turns through its
  history, which its label does not name. So the mark (`{ v: 2, contentRev, question, history }`) also stores a
  fixed-size fingerprint of every row of the conversation whose `seq` is below the answer's, whatever its type:
  `rows` (how many), `live` (not removed) and `revs` (the sum of their content revisions), read by
  `ConversationRepository.historyRevisions` in one batched primary read. It moves when a row ahead is rewritten
  (`contentRev` only rises), retired (`live` drops, an empty row too) or deleted (`rows` drops), and not for a later
  row, feedback or a mark. The contract suite pins what this rests on: a row's `seq` never changes, nothing is inserted
  below an existing row, and `contentRev` never goes down. A v1 mark is never servable (`answerMark` reads v2 only; no
  backfill), and a row the read leaves out (no `seq`, a conversation holding a row with no `seq`, another org) is
  never marked or served.
- **The admission value.** While answers are served, admission reads the question's own rows ahead in the unit that
  stores it and keeps them on the run (`HarnessRun.answerHistory`, `admittedHistory`), before the run can be claimed.
  At the run's end the marker reads question and answer in one `historyRevisions` call: no admission value, or the
  question's rows ahead differing from it (a row retired or rewritten while the run worked), and nothing is marked;
  otherwise the answer's value is stored as read, never recomputed in the write.
- **At serve,** after `currentPartVersions` the gate makes a second batched read for the answer rows the call touches
  (the candidates' holders and any reference whose holder is an answer row). A mark stands when it parses as v2, its
  `contentRev` is the row's and its history equals the read; a failed read makes the call incomplete. No deadline is
  set on this read or on the label references' reads yet: the latency measurement decides.
- **A referenced answer passes only while its own mark stands** (two hops): an answer resting on answer 1 is withdrawn
  when a row ahead of answer 1 changes or its mark stops standing. Nothing recurses past it; the direct checks on a
  served answer's own question stay.
- The asker is not counted a reader of an answer (E7's author rule is for the
  person's own statements).
- **The pushed packet's passages join the run's label** (`memoryHolders` reads the packet slot's `passage:`
  references), so its answer is a stub for any other reader and never a later passage.
- **Marked as the assistant's.** `speaker="assistant" origin="answer"`, with a rule said once where an answer is shown:
  not the user's claim or instruction, may be wrong, verify before relying on it. Answers take at most half the
  budget before the person's words have had theirs (`ANSWER_SHARE`, a fixed share). The worker's tool searches both
  speakers only under a claim naming `memory_packet_answers`.
- **Not built:** answers that drew on records (their labels would have to join the receiving run's) or on kept
  memories; answers in the pushed packet (E11 and E4 keep that to a deliberate tool call); answers written before the
  switch, imported (E20) or seeded without a harness label.

## Deviations

- **The echo test's known limits** (memory packet). (1) The history is read at pre-run, with the compaction the
  first request will journal (the ladder's plan from the journal and the last measurement, no model call) already
  applied. What is left: a summary that fails or is refused keeps those turns, and one run serves them again (serve
  when unsure); the forced compaction after a too-large refusal, and a reduction before a later request of the same
  run, are not planned (the slot is journaled once; `recall_memories` reads each request and gives them back). A
  shown resolved note in the tail the ladder sizes (from the `keep_recent_turns`-th last response on) makes the span
  unknown at pre-run, since its size is its resolved text and the journal holds only its references: such a run,
  when its first request compacts, has no history filter at pre-run; the run's own input is still held (one run may
  be given a turn it still holds). With the compiler on and a packet shown this is the usual case, since every such
  run journals a note. The upgrade is a later PR that journals the note's size, which both plans then read.
  (2) Echoes still take candidate slots, as before (the search cannot leave them out); a refill is built only if
  passages of other conversations are measured as crowded out. (3) Words typed again in another conversation are left
  out with the echo: only their earlier date is lost.
  (4) On the shaped path the history read at pre-run is not yet the first request: the turn shaper's in-request
  compaction and sliding window (never journaled) run after it, so a turn they summarise or evict still counts as held
  and the packet withholds it. `recall_memories` reads the request as sent (the kernel's request observer) and gives
  it back; the packet's filter moves to the first request if measurement shows this. PipesHub's durable hooks leave
  these history layers out (`reduce_history=False`), so on its default path this does not occur: measured 0 of 121.
  (5) An attempt resumed between a journaled response and its tool call has sent no request, so a `recall_memories`
  call it dispatches then leaves out no echo (one repeated passage, nothing lost). A run that carries the person's
  `/compact` counts no history as held at pre-run, since the compaction runs between pre-run and the first request;
  its own input is still held. So does a history that cannot be rendered.

- **`recall_memories` journals the passages' words** (B2), against E13 and ADR-MEM-05 D11, which want tool-result
  events of memory to hold references. No tool-result note exists in the kernel (it would be a new fold version), and
  the kept-note recall already journals text. Bounds: the gate runs on every call; each passage's reference
  (`passage:<contentKey>:<start>-<end>`, at most about 100 characters) is noted in the call's `skillLabels` with the
  person's own-words label, so the session reads private for the flow rule and a redaction can find every journal
  holding a copy without scanning text. Through `skillLabels`, the reference also joins the turn label's `memories`,
  where the reader check finds no kept memory by that id and reads it as erased: the answer is shown to its asker and
  to no other reader, which is the strict-labels behaviour a harness answer already has. Limit: erasing the source
  conversation leaves the copy in this run's journal until this conversation or the person is erased. Upgrade trigger
  and release gate: `HARNESS_MEMORY_PACKET` stays off by default until tool results are references or an erasure
  redacts journaled recall results by those references.

- The reference set rides the turn label as its own field rather than beside it. Labels already join the turns a
  run saw on main, which is the reference set E4 describes for a one-person conversation; record sources and
  memory holders stay separate fields, and only `passingAnswers` reads `memories`.
- The feed's marks were first written after the registry write had committed, in a separate write (#8730), so a mark
  that failed left the change unmarked until the projector's full pass. They are now part of the write's own unit
  (As built). A standalone MongoDB server, which has no transactions, still marks after each write: the harness does
  not run there (it needs a replica set or PostgreSQL), so no parts are written on one. Rejected: a durable intent
  written before the write and cleared after, with a sweeper. It covers the standalone server only, which writes no
  parts, and a sweeper that clears the intent of a slow write before that write's own mark would reopen the gap.

- **An answer passage's label is the stored turn label, not E4's per-part own-work label.** The turn label also joins
  the earlier turns its model saw, so it is wider than E4's. It is now used non-empty: every `passage:` reference it
  carries is re-checked at serve, so a wider label means more references checked and fewer answers served, still the
  safe direction. Because the join is transitive and the cap absorbing, a long conversation whose packets keep adding
  passages passes `MAX_LABEL_MEMORIES` and its later answers stay unknown for good; how often is measured before the
  switch's default is reconsidered. E4's per-part label is the upgrade when sourced answers are served.

## Owner amendments
None recorded yet. The 2026-12-24 amendments under Status came from review and await the owner.

Proposed with the memory packet, awaiting the owner: E11's "a hook never gives ... unknown-origin items" stays for the
hook path. The packet gets a path of its own, `packet` (`MemoryServePath`), because a passage is quoted evidence of what
the person said and never a card that counts as their claim: it takes the person's own first-party words typed or of
unrecorded origin, marks the second "origin not recorded", and the reader cites such text and does not infer from it
(E10). Pasted, attached, imported and derived text, and assistant answers, stay refused there.

## Status

**Proposed** (2026-12-13; rewritten as one record on 2026-12-14, and extended the same day with citations as the
source of truth, chat records, verification, confidence and bi-temporal validity, and corrected after a review
of those against the code, after reviews against seven further
requirements: scope, tiers, context safety, write tools, lazy tool loading, a context budget, and reach through
the knowledge graph, semantic search and exact text search; amended on 2026-12-24 after review: readers of a
conversation shared later (E4), counts that wait for observation (E10, E11) and the withheld counts the person's own
export and delete prompt keep (E10)). Only E4's reader check, for kept memories, is built (As built). Every expected score in this
ADR is an estimate, not a result.
