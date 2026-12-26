# ADR-MEM-04: "Forget that" asks the person, then forgets for good

- Builds on: ADR-MEM-03 D4 (tombstones; the `forget` tool its Deviations left waiting on an approval design), ADR-MEM-01
  (writes settle against the turn's integrity), ADR-SCH-01 D2–D3 and ADR-SCH-03 D5 (a harness tool that always asks,
  and a Node write made only from the person's own journaled approval), ADR-OWD-09 (layered approval rules).
- Supersedes: ADR-MEM-03 D4's `forget` bullet (settling a forget at the turn's end by its label).

## Context

A person can delete a memory on the Memories page, and since ADR-MEM-03 D4a a deleted fact stays deleted: a tombstone
sends the same words, said again, to review. The same fact in other words can be saved without one. In a chat, "forget
that" still has no tool behind it. The model can only say it can't, or call `remember` with a correction, which keeps
the old fact for audit.

ADR-MEM-03 planned a `forget(memory_id)` that settles at the turn's end: delete in a `first_party` turn, otherwise mark
for the person to confirm. Building it showed two problems:

- **It needs a new store or a journal change.** A pending forget has to live somewhere until settlement, and the
  Memories page would need a "marked for forgetting" state that no listing knows.
- **It decides the wrong thing.** The turn's label says whether outside content reached the turn, not whether the
  person wants this memory gone. A `first_party` turn can still have the model misread "forget the Acme stuff" and
  pick the wrong memory. A deletion is the person's decision, about a memory they can see.

The harness already has the mechanism for "the person decides this one call". The schedules toolset (ADR-SCH-01 D3,
ADR-SCH-03 D5) uses it:

- **Always asks.** `ScheduleAsks` (`app/harness/schedules.py`) makes every create, update and delete ask. It offers no
  conversation grant, so no "allow for this conversation" and no org or agent rule can let one through: layers only
  narrow (`harness_core/effects/policy.py`, `stricter`).
- **The card shows what changes.** A harness schedule card reads the schedule's current values in the browser, as
  the person (`schedule-summary.tsx`). They are never journaled, since `interaction.explained` has no field for them.
- **Node writes only from the person's own decision.** `ChatScheduleService.assertApprovedCall`
  (`chat-schedules.ts`) reads the run's journal for that interaction. It requires an `approved` decision by the run's
  person, not an approver or a `system` grant, of exactly this call's arguments, or the edited ones.
- **Nobody is left unasked.** A durable run always has someone to ask (`tool_rules.py`). Children, `code_task` engine
  children and trigger-fired runs are not offered the tool at all (`assembler.py`).
- **Execution after approval.** `execute()` runs only after the hold returns approved (`effects/runner.py`). A
  `write` call is fenced by an intent and replayed from its record, so a crash never runs it twice blind.

## Decision

### D1. `forget_memory`: one memory per call, always asked

A harness built-in tool beside `remember` and `recall_memories`, offered where they are: a run with a memory pin that
grants `user` or `session` writes.

- **Arguments:** `memory_id`, the id the run was shown in its remembered notes or in `recall_memories` results. One
  memory per call, so each card names exactly one memory. Several "forget" requests are several cards, and the
  existing Allow all covers a batch with one click.
- **Declared effect:** `write`, sink `self`, risk `destructive`, idempotent. Forgetting an already forgotten memory
  answers that it is gone, so a retry after a crash is safe.
- **Always asks:** `MemoryAsks`, a wrapper like `ScheduleAsks`, makes every valid call ask and offers no conversation
  grant (`conversationGrant: false`, `grant_answers` false). No org, agent or deployment rule can relax it.
- **Calls that can't succeed are not asked about.** An unknown id, someone else's memory, an agent-scope memory, or a
  personal memory in a shared conversation is refused by the tool without a card, as `ScheduleAsks` does. Before
  asking, `consult` checks the memory through the run's memory route. If that check is unavailable the call is still
  asked, and Node decides.
- **Model wording:** use it when the person asks to forget or delete something remembered, never to tidy up or to
  replace a fact (that is `remember` with `replaces`). Don't tell the person it is gone until the result says so.

### D2. The card shows the memory, read by its owner

- **Wording:** the card's action is "Forget a memory" (`CARD_LABELS`-style label per tool id), and its body is
  the memory's text and scope ("about you" or "in this conversation"). Below it: "This deletes the memory. If it comes
  up in a chat again, it may be saved again." The tombstone holds back the same words only, so the card promises no more.
- **The text is read in the browser, as the person,** through a new owner-only `GET
  /api/v1/agent-harness/memories/:memoryId` (404 to anyone else). Nothing of the memory goes into the journal or the
  interaction, as for schedule cards. A viewer of a shared conversation sees only "Forget a memory", since the read
  404s for them and they can't approve it anyway (D3).
- **No edit:** the card offers Allow and Deny, never editing the id.

### D3. Node forgets only on the person's own approval of exactly this call

A new internal route, `POST /agent-harness/internal/runs/:runId/memories/:memoryId/forget` (attempt token, fenced),
with `interactionId` and `callArgsDigest`. `MemoryService.forgetForRun`:

1. **Approval:** the run's journal holds an `approved` decision of that interaction by the run's person, not an
   approver, not `system`, of a call whose digest matches `{memory_id}`. `assertApprovedCall` is moved to a shared
   helper both services use, so the rule is written once.
2. **Ownership and scope:** the memory is the run person's own, `user` or `session` scope. In a shared conversation
   only `session` scope, matching what the run can be given (ARCHITECTURE 4.9). Memory policy is on and the person has
   not turned memory off.
3. **Forget:** the same path as `deleteOwn`: bury, then delete only while the memory still holds the words buried
   (an edit landing in between is read and buried in turn), then bury again. The tombstone records every memory whose
   delete buried it (`memoryIds`), and accepting a memory on review never lifts a tombstone its own delete wrote, so
   an acceptance racing the forget keeps it in any order, however many memories of the fact are deleted at once, and
   without a transaction (one lane runs standalone Mongo).
   A memory already gone answers `{forgotten: false, reason: "gone"}`, not an error.
4. **Log:** `memory.forgotten` with org, run, scope and outcome. Never the text.

The worker's `NodeMemorySource.forget` calls it with the interaction id and digest the runner put on the
`ToolContext`. The in-memory source implements the same contract for tests.

### D4. Where it is not offered

- **Runs with nobody watching:** schedule and trigger firings. Their input can be an outside payload, and nobody is
  there to answer the card until the firing's deadline. This matches `remember`, which proposes nothing there.
- **Child runs and coding engines:** sub-agents, `code_task` engine children and engine runs. A forget is asked for
  in chat, by the person, to the chat's own model. The engine hand-off keeps its `remember` list and gains no forget.
- **Agent-scope memories:** never from a chat. They are the agent's, and their owner edits the agent.

### D5. What the person sees afterwards

- **The step:** the activity step says "Forgot a memory" (a built-in in the tool display registry, translated in every
  locale). The memory's text is never repeated in a step, so a shared conversation's viewers learn nothing. A declined
  forget shows as Denied on its card; one that could not be made shows as a failed step, and the model says why.
- **The Memories page:** the memory no longer appears. The same words proposed again wait for review there
  (tombstone); the same fact in other words can be saved again.

### Not doing, and when to revisit

- **Forget by description** ("forget everything about Acme"): the model finds candidates with `recall_memories` and
  asks one card each. A bulk tool would put several memories behind one decision the person may not read closely.
  Revisit if people often forget more than five at once.
- **Undo:** a forgotten memory is deleted, as on the Memories page. Remembering it again in the same
  words needs one review click because of the tombstone; in other words it may be saved without one. No trash.
- **Forgetting from engines:** revisit only if engines get a person-facing card path for their own tools.

### Tests (pre-registered)

- **Policy (Python):** `MemoryAsks` asks for every valid call under every layer combination, including an org layer
  of `allow` for writes and a tool rule of `allow`. Its card offers no grant. Each impossible call (unknown, other
  person, agent scope, user scope in a shared conversation) runs without a card and is refused by the tool. A
  `consult` failure still asks.
- **Tool (Python):** the schema (one `memory_id`), the effect tags, the result wording for forgotten, declined and
  gone. A replayed call after a crash does not call Node twice.
- **Offer (Python):** not offered to a child, an engine, a `code_task` child or a trigger-fired run, nor without a
  `user`/`session` write scope.
- **Node service:** forgets only on the person's own approval of this exact call. It refuses no decision, a denial,
  an approver's or `system` approval, another call's digest, another person's memory, agent scope, and user scope in
  a shared conversation. It buries the fact, and an acceptance racing it leaves it buried. An already-gone memory
  answers `gone`.
- **Node routes and OpenAPI:** the internal route (fenced, attempt token) and `GET /memories/:memoryId` (owner only)
  are in `pipeshub-openapi.yaml`. The scope-family and object-field spec tests cover them.
- **Stores:** no store change. Forget uses `get`, `bury` and `delete`, already in the contract on all three stores.
- **Frontend:** the card's wording, the owner's read of the text, a viewer's card without it, and the step's three
  outcomes.
- **End-to-end (journey runner, scripted model):** `remember` keeps a fact; the model's `forget_memory` on it is asked
  on a card; Deny keeps it, Allow removes it from the person's memories, and the same words said again wait for review.
  A feature of the journey registry, so the runner's full tier runs it on every stack it drives.

## As built

- **Node.** `domain/own-approval.ts` (`ownApprovalProblem`): the person's own approval of exactly a call, moved out of
  `ChatScheduleService` so schedules and forgets share one rule. `MemoryService.forgettableForRun` and `forgetForRun`
  (`FORGET_MEMORY_TOOL_ID = 'pipeshub@memory/forget_memory'`), with the run journal as a new optional `journal`
  dependency (bound to the execution service; absent, forgetting answers 503). A run may forget only where its pin
  grants the person's own scopes and memory is on (`MEMORY_WRITE_NOT_GRANTED` otherwise, as `propose`). A new refusal
  `MEMORY_FORGET_NOT_APPROVED` (403) in the error contract. Routes: `GET
  …/internal/runs/:runId/memories/:memoryId/forgettable` and `POST …/forget` (attempt token, fenced, a per-run rate
  limit of 30 a minute as the schedules routes have), and the owner-only `GET /api/v1/agent-harness/memories/:memoryId`;
  all three in the OpenAPI and the QA-26 inventory. `callArgsDigest` is the worker's `sha256:`-prefixed digest.
- **Worker.** `ForgetMemoryTool` (`harness_core/memories/forget_tool.py`): one `memory_id`, effect `write`, sink
  `self`, risk `destructive`, idempotent; it names the approval it ran under (`ToolContext.interaction_id` and
  `args_digest`) and the host decides. `MemorySource` gains `forgettable` and `forget_approved` (Node and in-memory,
  three cases in the shared contract, the Node one against the real routes). The model's id is one encoded path
  segment, so no id reaches another route. `MemoryAsks` (`app/harness/memory_asks.py`) wraps the run's policy after
  the schedules' wrapper. The assembler registers the tool for a run with a person in it (not a child, a sub-agent or
  a fired run) whose pin grants `user` or `session`; the engine path passes `forget=False`.
- **Frontend.** `isForgetMemory` (matched whole), the title "Forget a memory", `MemoryForgetSummary` (the memory read
  as the viewer through `MemoriesApi.get`, never its id), no conversation grant or "Don't ask again" on the card. The
  step's words come from a `forgetMemory` built-in in `tool-display.json`. Every string in all ten locales.
- **End to end.** The journey runner's `memory.forget` feature (`memory_forget_turn` in `deployment/e2e/journeys.py`,
  alone in its group): `remember` keeps a fact; `forget_memory` on it is asked on a card, Deny keeps it, Allow
  removes it from the Memories page, and the same words said again wait for review. It runs on every path whose turn
  the person starts in the web app: the loop paths, the assistant's search modes, deep mode and the job paths
  (MEM04-FU-1, MEM04-FU-2). On a job path the coder agent calls `forget_memory` before it hands off, and each forget
  turn must still run its job on the path's engine. The gate runs it on the opencode and Codex jobs; the Claude Code
  and ACP jobs run it in the full tier, since the forget is the parent's, the same code for every engine.

## Deviations

- **D5's step.** The design had the step itself say "Didn't forget it: you declined". As built, a decline shows as
  Denied on the card the person answered, and a refused forget as a failed step whose result the model words; the
  step's own label is only "Forgot a memory". Nothing of the memory reaches either.
- **Tombstones name their memory.** Review on #6933 found that an acceptance of the same memory could lift the
  tombstone a racing forget had just written and, with a failed final bury, leave the fact unburied with nothing to
  rebuild it from on retry. `MemoryTombstone.memoryIds`, every memory whose delete buried the fact (harness_0013
  adds `harness.memory_tombstones.memory_ids`; Mongo and in-memory alike; the people carrier copies it), and
  `unbury(…, {buriedBy})` close it at the cause. A set, not the last memory: two memories of one fact deleted at once
  would otherwise let an acceptance of the first lift the tombstone after the second's bury replaced its name. A
  delete is also conditional on the content it read (`MemoryStore.delete(…, {content})`), for every delete path.
- **A rejection that loses to an acceptance takes back only its own mark** (#8284). It lifted the whole tombstone, so
  a delete of the same fact from another memory, even one made after the acceptance, came back unburied.
  `MemoryStore.withdrawBury` removes only that memory from `memoryIds` and lifts the tombstone once it names none. It
  takes back the mark of every content an attempt buried (an edit between attempts changes the words), and a memory
  deleted meanwhile is buried again.
- **Corrections on a standalone MongoDB** (#8284). Accepting a correction retires the memory it replaces in the same
  transaction. A supported install may run MongoDB standalone (`REPLICA_SET_AVAILABLE=false`: an external standalone
  server on Compose, `mongodb.architecture=standalone` on Helm), and the memory routes do not check for a replica set,
  so `MongoMemoryStore` takes the move in steps there (`correctInSteps`). The replaced memory moves first, stamped
  `retiringSince`. Then the correction moves, only while it is as read, and a loss puts the memory back. Then the stamp
  goes. A crash in between leaves the memory hidden behind its correction, never current beside an accepted one, and a
  read after `REPAIR_AFTER_MS` finishes or undoes the move. A correction deleted before it was accepted gives back what
  it hid. `memory-store-standalone.mongo.itest.ts` holds the contract, the races and the crashes on this path.
- **The end-to-end case** runs in the journey runner (`memory.forget`), not as a Playwright harness spec: the runner
  drives the decisions through the same routes the chat uses and reads the person's memories back, which is what the
  case asserts.

- **Deep mode's coordinator holds it** (MEM04-FU-2). D4 offers the tool to the run the person is in, but deep mode's
  coordinator, the model the person talks to, was offered only its coordination tools and its sub-agents never
  `forget_memory`, so a deep turn could not forget (the 2026-11-30 lane run: no card, the memory kept). The
  coordinator now holds it beside its coordination tools and the person's question, where its run offers it
  (`COORDINATOR_MEMORY_TOOLS`, `app/agents/agent_loop/loops/orchestrator.py`); it is never a domain a plan hands to a
  sub-agent, nor in the pool a sub-agent with no tools of its own is given (`sub_agent_pool`).

## Owner amendments

- 2026-11-30: the owner asked for the design ("start the forget tool design"), then for it to be built in one PR with
  the ADR ("go ahead and build it in one PR").
- 2026-12-02: deep mode forgets too ("go ahead and build the deep mode forget fix").

## Status

**Accepted** (2026-11-30). Built as designed.
