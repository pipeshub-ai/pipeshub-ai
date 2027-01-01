# Context engineering: what the agent loop sends the model

This is the working reference for how a chat turn becomes the message list each model call receives. It covers history replay, the current request, the per-call shaping pipeline, protection and the final guard.

Read it before changing anything in:
- `app/agent_loop_lib/context/`
- `app/agent_loop_lib/hooks/middleware/builtin/` (the context layers)
- `app/agents/agent_loop/history_window.py`
- `_seed_conversation_history` in `app/agents/agent_loop/factory.py`
- `app/agents/agent_loop/converters.py` and the transports in `app/agent_loop_lib/transport/`
- `app/agents/agent_loop/intent.py` and `prompt_builder.py`

Section 3 is the contract every change must keep; the tests in §7 enforce it.

---

## 1. High-level design

```mermaid
flowchart LR
  UI[Web UI / API] --> Node[Node API<br/>formatPreviousConversations]
  Node -->|previousConversations<br/>failed / stopped / removed turns marked| Route[Python route<br/>/chat/stream, agent routes]
  Route --> Factory[PipesHubAgentFactory.create]
  Factory -->|mode != quick| Intent[intent: interpretation only]
  Factory --> Window[HistoryWindow<br/>bounded replay, ≤30% of budget]
  Factory --> Agent[Agent.run<br/>adds the person's words as the current request]
  Agent --> Step[Agent.step, every model call]
  Step --> Pipeline[PRE_MODEL pipeline<br/>build_context_pipeline]
  Pipeline --> Transport[converters / direct transports<br/>loop text as context notes]
  Transport --> Model[(Provider)]
  Model --> Step
```

Stored run history (`ContextManager`) is never changed by shaping. Each model call shapes a copy from scratch. The run's compaction memo makes that copy identical to the one before wherever nothing new had to be compacted.

## 2. The per-call pipeline

`app/agent_loop_lib/context/pipeline.py::build_context_pipeline(profile)` is the only place the layers are ordered. The chat factory (`_chat_context_profile`) and `ControlPlane` (`context_profile_from_config`) both call it, so the tests run exactly what production runs.

| Layer | Fires when | Does |
|---|---|---|
| image injectors | current-turn attachments | put images on a **copy of the current request** |
| L1 `budget_reduction` | always | cap each tool result (`fetch_record` has its own cap; `navigate` is told the cap and lists the rows that fit, and a listing cut later keeps whole rows from the first and still says that it is not the whole list) |
| L2 `artifact_compaction` | above trigger(.5) | old artifacts become references |
| L3 `tool_result_clearing` | above trigger(.5) | tool results older than 3 turns become references |
| L4 `loop_compaction` | above trigger(.6) | each run of unprotected messages becomes one deterministic summary |
| L6 `deterministic_compact` | above trigger(.85) | extractive shortening of unprotected messages |
| L7 `auto_compact` (chat: two tail ratios) | above trigger(.85) | LLM summary per run of unprotected messages |
| L5 `sliding_window` | above budget | evict unprotected groups oldest-first down to the low-water mark; protected tool groups last (WARNING) |
| L8 `synthesis_guard` | above budget | last-resort clearing; past the window raises `ContextBudgetExceeded` |
| L9 `context_invariants` | always | pairing repair, current-request check, window check |

How the budget and triggers are computed:
- `B = window − system prompt − tool schemas − reply reserve`.
- `trigger(r) = max(B·r, B − (1−r)·120K)`: the ratio up to the tuned 120K budget, then the same headroom (`ContextBudget.trigger_tokens`).
- `hard_limit_tokens = B + reply reserve`. Between `B` and the hard limit the request is sent with a warning; past it the call stops.

Three things keep the context stable from call to call:
- **The run's memo** (`context/compaction_memo.py`). It lives in `RunScope`, is never written to history and is not inherited by sub-agents. Each layer replays its earlier compactions from it on every call, over its trigger or not, so a prefix that was sent is sent the same way again. The sliding window records its evictions there too, so an evicted group stays evicted. A layer never rewrites a message another layer already compacted in that exact form, or that layer's replay would stop matching. The LLM summariser runs at most once per new run of messages.
- **Batches with a low-water mark** (`context/watermark.py`). Each layer has a low-water mark `LOW_WATER_FRACTION = 0.3` of the budget below its trigger. Over the trigger, a layer compacts only when that frees at least the band between the two; a smaller pass waits until enough has aged past its floor (keep-last-N, the tail, protected messages). A pass that runs compacts everything its floor allows, which reaches the mark whenever the floor permits. The sliding window evicts down to `B − 0.3·B` in one pass. Without this, at 8K–32K windows the turns a layer keeps already sat over its trigger, so every call compacted the one result that had just aged out and rewrote the request near its end.
- **Compaction markers.** Layers mark what they wrote with `compacted_by`, not with text sentinels.

Effect on 30 consecutive calls of one run on the production chain (`tests/unit/agents/agent_loop/test_context_pipeline_scenarios.py::test_compaction_comes_in_batches_so_most_calls_only_append`):

| Scenario | Prefix breaks before → after | Mean cached-prefix share before → after |
|---|---|---|
| 8K, 2K-char search results | 28 → 9 of 29 | 0.33 → 0.65 |
| 8K, 4K-char search results (a result is a quarter of the budget) | 29 → 15 | 0.31 → 0.38 |
| 32K, 8K-char search results | 27 → 9 | 0.27 → 0.59 |
| 200K, 60K-char `fetch_record` (protected; the window evicts) | 21 → 5 | 0.22 → 0.71 |
| 200K, 40K-char search results | 3 → 3 | 0.75 → 0.75 |

At 8K with 4K-char results the summariser ran 26 times before and 16 after.

## 3. The contract

| | Rule |
|---|---|
| I1 | The **current request**, meaning the person's own words for this turn, reaches every model call verbatim as the last human message. It is also anchored in the system prompt's per-turn band ("Current request (verbatim)"). |
| I2 | Earlier turns are history. Text the loop adds (summaries, nudges, plans, relocated images) is `UserMessage(injected=True)`. Every transport sends it wrapped as `<context_note source="agent">…</context_note>`, and the system prompt says those notes come from the runtime. |
| I3 | Every tool result follows the call that asked for it. |
| I4 | Shapers and injectors never modify stored messages (copy-on-write). |
| I5 | Shaping is deterministic, and a sent prefix stays stable unless budget pressure forces a change; that change comes in batches (§2). |
| I6 | A request fits the window, or the call stops with `ContextBudgetExceeded`. `Agent.step` ends the run without a model call, and the user sees `request_too_large` ("This conversation is too long…"). |
| I7 | Protected content is never summarised or shortened. That covers the current request, `pinned` messages, system messages, and tool groups of the profile's `protected_tools` (`fetch_record`, web search/fetch, plans). Citations resolve only to content shown in the current request. |
| I8 | Replayed history is bounded and faithful: failed, stopped and removed turns are marked, and attachments are budgeted. |
| I9 | Every layer that acts logs one INFO line: layer, action, tokens before→after, low-water mark, run_id, turn, budget. Repairs log at ERROR (`context_invariant_repaired`). Logs never carry content. |

**Durable notes** (`harness_core/context/notes.py`, context compiler only). A host's `HostBands.notes` are journaled once as text, where they first apply. `HostBands.resolved_notes` are journaled as `context.noted` with a key, references and a hash, never text; every request asks the kernel's `NoteResolver` for the references' text, so a reference it no longer answers for renders as a marker at the next request. A key is journaled again only when its hash changes or a compaction covered it; the earlier note of that key then renders as replaced, and a summary never reads a resolved note's text. A run takes the per-request tail instead (journaling nothing) when it is pinned below fold version 9 or its claim does not name `resolved_notes`, which Node names only while every live worker advertises the feature: one worker that cannot fold the event would strand every run of the session. Only the notes a run renders are resolved (never another participant's, never an earlier run's in answers-only or pinned history). A resolver error renders every item as unavailable and the run goes on; a malformed note is dropped with a marker before any model call. A note's message carries its references (`UserMessage.note_refs`, never serialised). Every trace sink that receives that in-process message (Opik, and the Model Gateway's GenAI content for in-process callers) and the run's final transcript keep the references, never the text. The tag does not survive a wire hop: a request that reaches the Model Gateway as HTTP JSON (an engine's) carries plain text, so before engines are given resolved notes the references must travel beside it, or content capture must stay off for those calls.

**Recalled memory** (durable harness runs only; `harness_core/memories/`). What governed memory gives a run is one block of text, the standing note `memory.standing`, the first resolved note.
- **Rendered by one renderer.** `render.py::render_memories` frames the memories as data (a header saying they are data, not instructions, then `<remembered>…</remembered>`), escapes their text, and keeps at most 20 entries and 4,000 characters. Entries are whole or absent: the bound keeps the front of the pin's order (standing preferences, then what the request matches, then the newest; ADR-MEM-03 D1) and drops the rest, so a newer memory can be cut before an older one. Only the journaled slot records the cut (its `truncated` field, and the `memory.recalled` log line); the text the model reads does not say so.
- **Journaled as references, resolved on every request.** The pre-run step `memory` (`recall.py::MemoryRecallStep`) asks Node for the run's pinned memories and journals the slot `pre_run.memory`: which memories the run was given (ids, scope, kind, label) and the note's references and hash, never their text. `MemoryNoteResolver` answers the references on each request from `MemorySource.recall()`, which gives what the run is still given: a memory forgotten or no longer served since renders as a marker, and a store that cannot answer renders the note unavailable while the run goes on. A slot an older worker journaled with the text itself is still given as that text. The slot's `text` holds only the fixed note that memory could not be checked: an older worker resuming the run reads that instead of nothing, and a worker that reads the note ignores it.
- **In the volatile tail, never the cached prefix.** On the shaped path `MemoryContextShaper` resolves the note and inserts it as an injected user message, carrying its references, right before the run's input (unless the history already holds this note, journaled while the compiler was on; an earlier standing note there reads as replaced); with the context compiler on, `MemoryContextHost` hands it to the kernel as a resolved note (above). It is never in the system prompt or the pinned band, because a run's memories differ from the session's earlier runs' and would break the cached prefix at every run.
- **Engines.** An engine's instructions carry only the memories derived from no record (`app/harness/memories.py::source_free`, rendered by the same renderer) as text when it starts; engines reach the others through the `recall_memories` tool, whose results Node checks against the person's access when it is called.
- **What can become standing** (memory v2 F; `harness_core/memories/standing.py`), while the deployment turns it on (`HARNESS_MEMORY_STANDING` on Node, which then names `memory_standing` on its claims). Node's settlement keeps nothing a run proposes on its own: each waits for its person ("waiting for your review" under the answer) before any later run is given it, and a memory whose owner's correction waits is no longer given. The worker wraps the run's `MemorySource` in `StandingGuard`: a memory resting on words found only in quoted or pasted ranges of the person's message (fenced blocks, `>` lines, forwarded or replied mail, quoted spans of four or more words; `quoted_ranges`) is refused, a directive (`preference`) needs at least half its words typed by the person, and a child or fired run keeps no directive. The after-turn pass is shown only the typed text (`typed_text`). The refusal is the fixed code `MEMORY_UNTRUSTED_SOURCE`, never the quoted words. An unmarked paste with no structure reads as typed: no entry point sends paste marks yet.

**Wrapping up** (durable loop only; `harness_core/kernel/durable/wrap.py`). The loop footer is `[loop: stale_rounds=K]`, with no step count. In the last `turn_limit.wrap_window` rounds, by whichever of the turn, token, cost or time limit is nearest, a note on the newest result says how many tool rounds are left and to save what has been found now; nothing is refused. Every ending note says to name what is missing and never to save an empty file. A run cut by a limit (not a failing provider), and a run about to end after its latest attempt to save failed (a save tool that errored, a script naming `OUTPUT_DIR` that did not exit 0, or any file the artifact store refused, whatever the exit code; a save counts only when its own result names a registered, visible file), gets a closing step in which only saving and run-ending calls are run; the others are refused by name. The tool list, system prompt and earlier messages are sent unchanged, so the provider's prompt cache holds (a budget cut still fits history to its reserve). If it calls anything there it gets one more such step, to save what is still missing or wrong, and after calls in that one an answer-only turn: at most `maxTurns + 3` model calls, turns the strategy takes itself aside. Nothing here reads the request. A reply without a tool call ends it at any step, and so does a tool that ends the run (`final_answer`), which goes through the same decisions: the step for a failed save, the earlier answer kept, the limit reported. The restriction to saving calls is a cost guard, not a permission boundary: a worker from before this behaviour that takes over such a turn runs its pending calls under the ordinary policy. When a run that was ending by itself saved nothing in its step, what it had already answered stays and the new reply is appended (`wrap.py::with_addition` shows one of them alone only when it holds the other word for word). One decision (`driver.py::_ending_answer`) does this for every such ending: a reply or a run-ending tool, in either step or the turn after the last one; a provider or budget failure there, or a limit that ends later work with no answer written, keeps the earlier answer too, and a budget stop or a provider that kept refusing is reported as the limit that cut the run. A reply that a review or the verify gate sends back to work, followed by further tool rounds, is answered anew. The wrap-up reserve holds the answer's share and the saving step's apart: twice the answer's where the token cap has room for 30 answer shares (about 1M), otherwise half of it, with the saving step drawing the whole share and the answer after it the half. Of a deadline, the saving step keeps a tenth of the run's time, at most one answer's reserve. A cut run that saved a file while ending says on its card, naming one of the files saved then, that the file's last part may be missing. Each step is journaled (`closing`), so a resumed attempt decides the same. The names the card reports as missing come from `requested_files`, which claims a name only on a plain save phrase, after "as" only when nothing that could be said about the name follows it, and not at all in a request over 20,000 characters; it decides only that wording. Not covered: a result shelved out of the prompt cannot be read back in a closing step, and a model call or tool already in progress at the run's deadline is not protected.

**The pre-run memory packet** (memory v2 B1; `harness_core/memories/packet.py`, `app/harness/memory_packet.py`). Passages of the person's earlier conversations that a search for the request found, pushed once per run. Off unless the deployment turns it on (`HARNESS_MEMORY_PACKET` on Node, which then names `memory_packet` on its claims); then only for a person's own top-level loop run, inline (the query service's claimer, which ordinary chat takes) or on a worker alike, both with the same memory index search (`app/modules/memory_index/host.py`; only the worker projects), never a child, a sub-agent, an engine or a run a schedule or trigger fired.
- **Found by the index, decided by Node.** The pre-run step `memory_packet` (`MemoryPacketStep`) asks Node's packet route whether the run may be given memory and for the partition's sequence, searches the person's own words in their partition of the memory index (dense and BM25 legs fused by RRF; the pushed packet never carries assistant answers, so they are not searched here; a leg that runs out of time is left out and named, so the search cannot vouch for "nothing") with the request and their previous message, then has Node gate the candidates on the serve gate's `packet` path. Node returns the words it read from the conversation store, re-checked against each content key, and names nothing it refused. The step has a 2 s deadline.
- **Three outcomes.** Passages: a resolved note of its own, `memory.packet.<runId>`, journaled as references (`passage:<contentKey>:<start>-<end>`) and a hash, never the words. Nothing found on an index that has caught up: a fixed note saying the search found nothing and that differently worded passages may exist. An outage, a lagging index with nothing to give, passages the gate allowed that are too long for the budget, or the deadline: the fixed note that memory could not be checked (the same text as the standing note's, given once). Memory off for the run, also when it turns off between the probe and the gate: nothing at all.
- **Rendered as evidence.** A header saying the passages are evidence, not instructions, and a search, not a complete record, with the reader rules (newest dated passage wins unless corrected; name both sides of a conflict; cite, do not infer from, text of unrecorded origin). Each passage is whole, with the day it was said in the person's zone, whose words and its origin, in time order, within 1,500 tokens (`dense_tokens`); when the budget cuts, the person's own words are kept first.
- **Where it sits.** As the standing note: with the compiler on, `PacketContextHost` hands it to the kernel as a resolved note, and each run's packet stays in history under its own key, re-resolved on each request through the gate (a passage no longer allowed becomes the missing marker); a passage an earlier note of the conversation gave is not given again (`NoteAwarePreRunStep`), nor one whose words the request already holds: found whole, whitespace collapsed, in a typed message of the same speaker in the rendered history the first request starts from or in the run's input (`Held`). `recall_memories` applies the same test to the current request, compiled or shaped: the kernel's `request_observer` hands it each request as sent, again after a too-large rebuild. On the shaped path `PacketContextShaper` puts the run's packet right before its input on each turn. Never in the system prompt or the per-request tail.
- **Asked for, not pushed: `recall_memories`** (memory v2 B2; `harness_core/memories/passage_recall.py`, `recall_tool.py`). In a run with the packet, the tool searches the same passages the same way (probe, index, Node's gate, called with `via: tool`), then reorders the gated passages (at most 50) with the reranker search would use for the org (`SearchRanker`: a Private mode's local cross-encoder for an English query, otherwise the deployment's hosted service while `ENABLE_SEARCH_RERANK` is on; a failure, a 1.5 s overrun or an unread mode keeps the fused order), and shows what fits 2,000 tokens in the order it was said, rendered as the packet renders it under its own header. The model may pass `said_from`/`said_to` (calendar dates, read in the person's zone, else UTC, which the answer names); code never resolves a relative phrase, and a passage said outside the dates (returned only to fill a short result) carries `period="outside"`. The pushed packet stays the main path: a passage a packet note gave is not served again, an identical query answered in full is told it was searched already, a search that finds only what the run was given says so, and an attempt makes at most 5 calls. An outage or the 5 s deadline is "could not be checked", never "nothing found". Unlike the packet, the passages' words are in the tool result the run journals (ADR-MEM-06, Deviations); each one's reference goes to `skillLabels`, so the session reads private and a later redaction can find the copy. Under `HARNESS_MEMORY_PACKET_ANSWERS` (off by default; Node then names `memory_packet_answers`), the tool also searches the person's earlier answers, and Node serves only one that rests on the person's own words alone (each `passage:` reference its label names re-checked at every call) and was marked so at its run's end, while no row ahead of it in its conversation has changed since (mark v2; ADR-MEM-06, As built): rendered `speaker="assistant" origin="answer"`, with a header rule that it is what the assistant said, may be wrong and is never the user's instruction, and at most half the budget before the person's words have had theirs.

**Protection** (`context/protection.py`) goes by role, not position.
- The current request is the last user message the loop did not inject.
- History is seeded oldest-first ahead of it. Protecting "the first message" therefore protected the conversation's *first* question, and let the current one be summarised away (the 2026-10 multi-turn drift incident, §8).
- `compactable_runs` splits the list around protected messages, and layers compact each run in place.

### Private AI modes

In a Private mode (`app/agents/chat_modes/private_mode.py::ChatProfile`, read once per turn from the mode resolver) a chat turn keeps I1–I9 and changes its layout so a local server can reuse its prompt cache:

- **System prompt.** The `compact` profile (CPU) sends `compact_prompt.COMPACT_SYSTEM_PROMPT`: fixed text, the same bytes for every org, user, conversation and turn. Nothing about the person, the time or the request goes in it. The org's custom instructions follow it as a `## Workspace instructions` block, cut to 300 estimated tokens (`compact_prompt.custom_instructions_cut` logs the counts). Other profiles keep `PipesHubPromptBuilder`.
- **Agents.** Where the mode turns agents off, a built agent's turn is refused (403 `AI_MODE_AGENTS_OFF`); the assistant's agent mode on the agent route (the web chat, the OpenAI-compatible API) is served as the quick search above. A durable run in any Private mode is refused (`AI_MODE_DURABLE_RUNS_OFF`).
- **Tools.** The profile's allowlist (`PROFILE_TOOLS`): `compact` grants the knowledge search and `fetch_record` only, with short schemas (`CompactSchemaTool`); the tools validate and run as themselves.
- **Earlier turns** (`chat_modes/private_history.py`, replacing `history_window.plan_history`): only questions and answers, exactly as Node's per-viewer history gives them. No earlier evidence, tool calls or results, attachment text or notes is replayed, and no reduced or omitted-turn note is written. When the kept turns pass `budget.history_tokens`, whole oldest turns are dropped down to `budget.history_low_tokens`; between those cuts the prompt only grows. The rule follows from the conversation alone, so every request sees the same cut. No model is called.
- **This turn.** Evidence is retrieved for the person asking now, also on a follow-up (the retrieval query is the previous question plus this one, with no rewrite). It goes into the current request as `<doc id="refN" title="…">` elements after the person's words (`goal.attachment_text`), within `budget.evidence_tokens`; the system prompt gains nothing per turn.
- **Citations.** Only ids of this turn's evidence are kept (`evidence.accept_turn_citations`, run before `normalize_citations_and_chunks`): any other link keeps its words and loses its target, and a bare id or URL outside the set is removed.
- **Side calls** the mode turns off (grep generation, the `/search` rewrite and expansion, the LLM summariser of L7) do not run; their deterministic fallbacks do.
- A tool call a local model writes as text is read as a call only when it is the whole reply, offered, valid, names only records shown, and does not occur in the model's input (`text_tool_calls.py`).
- **Thinking** is off unless the asker picked a reasoning effort (a local model's factory sends `none` otherwise). With one, the local model wire turns it on for that request only, capped on the server (`thinking_budget_tokens` from `budget.thinking_tokens`), with the answer's own `max_tokens` on top (`ai_mode/local_wire.py::_apply_thinking`). It streams as reasoning, is stored as the answer's `reasoning`, and is never replayed: earlier turns are questions and answers only. A thinking request renders a different system turn on Gemma (its thinking switch), so it reuses no cached prefix and is never the prefix slots are warmed with.

## 4. One turn, end to end

1. **Node** (`formatPreviousConversations`) sends the saved rows. A failed turn becomes `{role: bot_response, content: "", status: failed}`, and a stopped answer carries `status: stopped`. An answer removed because a file it used was deleted (`sourceRemoved` on the row) goes as `{role: bot_response, content: "", status: source_removed}`, and `turn_outcome.replayed_answer` gives the model only its marker (the answer is gone; do not rely on it or reconstruct it), never an empty answer or any text that reached it.
2. **Factory.**
   - In non-`quick` modes the intent step produces an **interpretation**. It goes into the system prompt as "How the request was interpreted" and never replaces the person's words.
   - The goal carries `user_message` (verbatim), `interpretation` and `attachment_text`.
3. **HistoryWindow** (`agents/agent_loop/history_window.py`).
   - Replays at most `HISTORY_SHARE = 0.30` of the message budget.
   - The newest exchanges stay whole; older ones are reduced to the question, the opening of the answer and the tools used. The rest are dropped behind one note.
   - Placeholders close failed, stopped, removed or unanswered turns, so two human turns are never adjacent.
   - Earlier attachments render within half the history share; cut records name `knowledgegraph__fetch_record`.
4. **Current-turn attachments** render within `CURRENT_ATTACHMENT_SHARE = 0.40` of the budget, minus the person's words. Their images go through the request's `ImageAdmission` and are tagged `user_attached`, so the transport image cap keeps them before fetched figures.
5. **`Agent.run`** adds `goal.request_text()` as the current `UserMessage`.
6. **Every call:** shape (§2), then the transports render injected messages as context notes. Providers that reject images in tool results get them relocated into one injected user message (`transport/tool_images.py`).
7. **Sub-agents** receive the parent's verbatim current request ahead of their task. They get their own memo and no parent image injection.

## 5. Citations across turns

`refN` ids are numbered per request. Anything replayed has its `refN`/`refN.xyz` rewritten to the URL it stood for, or to `earlier-turn source` when unknown (`utils/citations.py::rewrite_request_refs`). That covers tool-result previews, transcript parts and durable artifacts. A copied ref therefore never resolves to a different record in a later turn.

The next page of a list is asked for with a short handle (`cursor="after29-7f3a2c"`), not with the knowledge hub's signed cursor of about a thousand characters, which a model copies wrongly. The cursor stays in the run's tool state (`agents/actions/knowledge_graph/ops/page_handles.py`), with the list it goes on with. A handle printed in an earlier turn, or by a process that is gone, is looked up by reading the same list again up to the row it names; when the rows up to there are no longer the same, it is refused with the call that starts the list again. A page asked for by its number in a turn that did not read the pages before it is counted in limits, and says so. It is held to its own rows only (`after51-100-7f3a2c`), and the page that follows it in a later turn says that the others were not checked. The cursor carried the list's filters, the handle does not: so every call printed for a list names its filters and its limit, and a handle in a call for another list is refused. A page asked for by its number, without the depth or a filter that this run opened the list with, goes on with that list and says so; where two open lists fit, the tool asks which one and prints both calls. Whenever the call fits another list that this run showed, the page says which one it is of.

`retrieve_artifact_content(offset, limit)` pages large artifacts. A page is sized so L1 never cuts it, and the footer says which characters are shown.

## 6. Observability

| Log | Level | Meaning |
|---|---|---|
| `<layer>: …, a→b tokens (low_water=, run=, turn=, budget=)` | INFO | a layer acted (or replayed earlier compactions) |
| `history_seeded …` | INFO | turns whole/reduced/omitted, placeholders, attachment chars |
| `attachment_truncated …` | WARNING | an attachment was cut to its budget |
| protected group evicted | WARNING | protected content alone exceeded the window |
| `context_invariant_repaired` | ERROR | a layer lost the current request (a bug; the guard restored it) |
| `context_budget_exceeded` | ERROR | the request cannot fit the window; the run ends |

## 7. Tests that guard this

| Level | Where |
|---|---|
| Per-layer contract | `tests/unit/agent_loop_lib/hooks/middleware/builtin/test_protected_messages.py`, `test_context_invariants.py` |
| Policy | `tests/unit/agent_loop_lib/context/test_protection.py`, `test_compaction_memo.py` |
| Production chain scenarios and properties | `tests/unit/agents/agent_loop/test_context_pipeline_scenarios.py` (customer case across fetch sizes, small windows, pinned plans, images, prefix stability, summariser cost) |
| History | `test_history_window.py`, `test_bounded_history.py`, `test_attachment_images.py`, `test_history_seeding.py` |
| Wire format | `tests/unit/agents/agent_loop/transports/test_provider_payloads.py` (every provider) |
| Route end-to-end (scripted model) | `tests/integration/test_multi_turn_context_e2e.py` |
| Live | `integration-tests/ai_agents/integration_test_multi_turn_context_live.py` (40K window, long manuals, Agent Builder and universal assistant) |
| Private modes | `tests/integration/test_private_chat_turn_e2e.py` (layout, size, history, citations, conversation binding), `tests/integration/test_chat_turn_layout_golden.py` (no mode: byte-identical), `tests/unit/agents/chat_modes/test_private_history.py`, `test_evidence.py` |

A change to a layer must keep `test_protected_messages.py` and the scenario properties green. A new layer must be added in `build_context_pipeline` and in `OPTIONAL_LAYERS`, not wired by hand.

## 8. History

2026-10: a customer on 0.11.0 saw long multi-turn tool loops switch to the chat's first question.

- **Root cause:** every compaction layer kept `messages[0]`, which in a chat is the first question.
- **Present since** the agent loop's introduction.
- **The fix:**
  - protection by role, with the guard (P0);
  - honest wire roles and the verbatim request (P1);
  - one stable pipeline (P2);
  - citation and artifact correctness (P3a);
  - bounded history and attachments (P3b).

### Finding ids

Tests and comments cite these ids. Case labels next to them (`E2E-03`, `TP-05`, `HG-04`, …) name the test cases in the files that carry them.

| Id | Finding | Fixed in |
|---|---|---|
| CE-01 | Compaction protected `messages[0]`, the chat's first question, instead of the current request | P0 |
| CE-02 | The sliding window evicted before extractive compaction could make the request fit | P0 |
| CE-03 | An over-budget request was sent instead of failing | P0 |
| CE-04 | Current-turn images were attached to the first user message, and shaping changed stored history | P0 |
| CE-05 | Text the loop adds reached providers as plain user turns | P1 |
| CE-06 | Failed turns were dropped from history and stopped turns carried no marker | P1 |
| CE-07 | Outside `quick` mode the intent briefing replaced the person's words | P1 |
| CE-08 | The current request had no second anchor in the system prompt | P1 |
| CE-09 | Attachments and history were replayed with no size budget | P3b |
| CE-10 | Attachments skipped image admission, and the transport cap dropped the user's own image first | P3b |
| CE-11 | Direct transports crashed on a tool result with an image | P1 |
| CE-12 | Compaction changed the sent prefix from call to call and re-ran the summariser | P2 |
| CE-13 | Pinned messages and protected tools were honoured by only some layers | P2 |
| CE-14 | The follow-up heuristic matched substrings and pulled short questions back to old topics | P1 |
| CE-15 | Per-request `refN` ids survived in replayed text and resolved to other records | P3a |
| CE-16 | Sub-agents got a paraphrase of the request and shared the root's image stash | P2 |
| CE-17 | Retrieved images were delivered twice on non-multipart providers | P2 |
| CE-18 | `retrieve_artifact_content` could not page and was cut in the middle | P3a |
| CE-19 | Client-supplied `previousConversations` was accepted on create | #4560 |
| CE-20 | Direct transports split parallel tool results | #4561 |
| CE-21 | Reasoning is not replayed between steps of a run | open (measured on FRAMES first) |
| CE-22 | The token estimator ignored step footers and thinking | P2 |
| CE-23 | The factory and `ControlPlane` wired the layers differently | P2 |
| CE-24 | Smaller items: an unused `pin_first_n`, live and replayed tool-call ids colliding, dependency results read from the first user message | P2, P3a |
