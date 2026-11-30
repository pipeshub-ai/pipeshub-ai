# ADR-MEM-04: "Forget that" asks the person, then forgets for good

- Builds on: ADR-MEM-03 D4 (tombstones; the `forget` tool its Deviations left waiting on an approval design), ADR-MEM-01
  (writes settle against the turn's integrity), ADR-SCH-01 D2–D3 and ADR-SCH-03 D5 (a harness tool that always asks,
  and a Node write made only from the person's own journaled approval), ADR-OWD-09 (layered approval rules).
- Supersedes: ADR-MEM-03 D4's `forget` bullet (settling a forget at the turn's end by its label).

## Context

A person can delete a memory on the Memories page, and since ADR-MEM-03 D4a a deleted fact stays deleted: a tombstone
sends a later restatement to review. In a chat, "forget that" still has no tool behind it. The model can only say it
can't, or call `remember` with a correction, which keeps the old fact for audit.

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
  the memory's text and scope ("about you" or "in this conversation"). Below it: "It won't be used again or saved
  again from a mention unless you keep it."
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
3. **Forget:** the same path as `deleteOwn`: bury, delete, bury again, so an acceptance racing it still leaves the
   fact buried (ADR-MEM-03 D4a, as built). A memory already gone answers `{forgotten: false, reason: "gone"}`, not an
   error.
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

- **The step:** the activity step says "Forgot a memory", or "Didn't forget it: you declined" or "it was already
  gone". The memory's text is never repeated in a step, so a shared conversation's viewers learn nothing.
- **The Memories page:** the memory no longer appears. A later mention of the same fact waits for review there
  (tombstone).

## Not doing, and when to revisit

- **Forget by description** ("forget everything about Acme"): the model finds candidates with `recall_memories` and
  asks one card each. A bulk tool would put several memories behind one decision the person may not read closely.
  Revisit if people often forget more than five at once.
- **Undo:** a forgotten memory is deleted, as on the Memories page. Remembering it again needs one review click
  because of the tombstone. No trash.
- **Forgetting from engines:** revisit only if engines get a person-facing card path for their own tools.

## Tests (pre-registered)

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
- **End-to-end (harness project, scripted model):** a person says "forget that I work at Acme", the card shows the
  memory, Allow removes it from the Memories page, and a later mention waits for review. Deny keeps it. Run on the
  default and the `pg` lane.

## Status

**Proposed** (2026-11-30).
