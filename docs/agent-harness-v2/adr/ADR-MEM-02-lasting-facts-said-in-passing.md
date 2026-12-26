# ADR-MEM-02: Lasting facts said in passing become memories

- Builds on: P7.3 governed memory (the run's pin, `remember`, settlement at the run's end), ADR-MEM-01 (settlement
  reads integrity).
- Related: DEEPROUTE2 (`code_task`'s `remember` list on a hand-off), UX5 D-6 (follow-up suggestions, an extra model
  call after the answer).

## Context

A person asked "I am a CTO/Co-founder at PipesHub, what should I be working on next…" and nothing was remembered. The
run's model had `remember` among its tools (a tool in no toolset is always listed, even in lazy disclosure), and did
not call it. Three things made that likely:

- `remember`'s description asked for facts "only when the user states them or clearly implies they should persist".
  A role mentioned as the context of a question reads as neither.
- The turn was handed to the coding engine (`code_task`). On a hand-off, a fact is kept only if the model lists it
  in `code_task`'s `remember`, and the hand-off instruction asked for that only when "the person asked you to
  remember anything".
- Even with better wording, keeping a fact is a side task the model must choose in the middle of real work. In a
  busy turn it is skipped.

So memory depended on one model decision, made mid-turn, under wording that argued against it.

## Decision

1. **Wording.** `remember` asks for what the person asks to keep and for lasting facts about themselves said even
   in passing (role, company, team, responsibilities, location or time zone, tools, how they like answers), and
   not for task details or one-off requests. The hand-off instruction asks the same of `code_task`'s `remember`.
2. **An after-turn pass.** A post-run step (`memory_extraction`, `app/harness/assembly/memory_extraction.py`) reads
   the person's own message of the turn once the run has answered and proposes at most three lasting facts about
   them, as user-scope memories, through the run's memory route.
   - **Same governance as `remember`.** Each fact is a `MemoryProposal` to Node: the run's cap (10), the org's
     review policy and the turn's integrity (ADR-MEM-01) decide whether it is kept or waits for review.
   - **Only the person's words.** The model sees the message and the memories already known, never a document, a
     tool's result or the answer, so content an outsider wrote cannot plant a memory through it.
   - **No duplicates.** Facts already recalled, and everything the turn has proposed from any of its runs (Node's
     `proposed`, so a hand-off's engine child counts, plus `remember` and `code_task`'s `remember` items), are shown
     to the model as known. After the call, a fact that is an exact repeat is dropped: equal once case, spacing,
     quotes and sentence punctuation are set aside, never the symbols of a name, so `C++`, `C#` and `Node.js`, or
     `Java` and `JavaScript`, stay different facts. A reworded repeat is left to the model and to the review.
   - **Corrections.** Each user-scope memory the run was given, and each this turn proposed, is shown with its id; a
     fact that corrects one names it as `replaces`, kept only for those ids. Node then treats the two as it treats a
     `remember` correction (`MemoryService.replaced`): a memory the run was given is superseded (kept for audit, no
     longer recalled), and a pending proposal of this turn is withdrawn, the new fact taking over what that proposal
     replaced (none, or the memory it corrected), so a chain of corrections in one turn still retires the first.
     A correction whose memory was replaced or deleted before the turn settled replaces nothing: it waits for its
     person (ADR-MEM-03, "A correction that waits").
   - **No secrets.** A fact the secret redactor would change is dropped, never kept masked. The prompt also rules
     out credentials and sensitive personal details unless the person asks.
   - **Bounded.** One call on the run's own transport (charged to the run's ledger, as its turns are), a small
     output limit and one 8 s deadline over the whole pass (the memory reads, the call and the proposals). A call that fails, times out or answers nonsense proposes nothing, and the
     step never changes how the run ends.
3. **Which runs.** A person's own top-level turn that answered, whose pin grants user-scope writes: not a child run
   (an engine or sub-agent), not a run a schedule or event fired (no one wrote its message), not a `/run`. A routed
   turn is covered by its parent, which is where the turn ends.
4. **When.** Post-run, before the run's terminal commit, because settlement happens at that commit; a proposal made
   after it would not be settled with the turn. The answer has already streamed; the run's completed state can
   come up to the deadline later.

## As built

- `app/harness/assembly/memory_extraction.py`: `MemoryExtractionStep` (`PostRunStep`), `memory_extraction_steps`,
  `parse_memories`, `proposed_in_turn`. Assembled beside skill learning in `assembler._parts`, behind
  `MEMORY_EXTRACTION` (on in the product; off in tests that script no extra model call, `tests/conftest.py`
  `_memory_extraction_off`, marker `memory_extraction`).
- Wording: `harness_core/memories/tool.py` (`RememberTool.description`), `handoff_instructions.REMEMBER_IN_HANDOFF`.
- Tests: `tests/unit/harness/test_mem02_incidental_facts.py`: the owner's case, what the model is shown, outcomes,
  de-duplication against recalled and same-turn memories, secrets and malformed replies, the three-fact cap, the
  deadline, a refusal part-way, an unreachable recall, which runs get the step, and the assembled run.

## Deviations

- Engine runs have no post-run steps (the engine kernel runs none). An engine run is a child of the turn that
  routed to it, and that parent has the pass, so no turn is left without it.

## Owner amendments

- 2026-11-28: both layers, wording and an after-turn pass, chosen over either alone; the pass is one small call per
  turn after the answer.

## Status

**Accepted** (2026-11-28), owner direction: "it was in the context of the query and not directly mentioned but it
should have worked".
