import { describe, it, expect, vi } from 'vitest';
import { withArtifactCard } from '../code-tasks';
import { buildChatArtifact } from '../utils/build-chat-artifact';
import { createAGUIEventHandler, type AGUIStreamTracking } from '../agui-event-handler';
import type { StreamMessageCallbacks } from '../api';
import type { SSEEvent } from '@/lib/api';
import { ChatStreamError } from '../stream-error';

function frame(type: string, fields: Record<string, unknown> = {}): SSEEvent {
  return { event: type, data: { type, ...fields } };
}

function makeCallbacks(): {
  callbacks: StreamMessageCallbacks;
  spies: Record<string, ReturnType<typeof vi.fn>>;
} {
  const spies = {
    onConnected: vi.fn(),
    onStatus: vi.fn(),
    onChunk: vi.fn(),
    onComplete: vi.fn(),
    onArtifact: vi.fn(),
    onAskUserQuestion: vi.fn(),
    onCustomEvent: vi.fn(),
    onAnswerFinal: vi.fn(),
    onReasoning: vi.fn(),
    onParts: vi.fn(),
    onPlan: vi.fn(),
    onError: vi.fn(),
  };
  return { callbacks: spies as unknown as StreamMessageCallbacks, spies };
}

describe('createAGUIEventHandler', () => {
  it('accumulates TEXT_MESSAGE_CONTENT deltas and forwards them via onChunk', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'Hello, ' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'world!' }));

    expect(spies.onChunk).toHaveBeenCalledTimes(2);
    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: 'world!',
      accumulated: 'Hello, world!',
      citations: [],
    });
  });

  it.each([
    [{ dashboardId: 'd-1', baseVersion: 3 }, { dashboardId: 'd-1', baseVersion: 3 }],
    [{ dashboardId: 'd-1' }, {}],
    [{ baseVersion: 3 }, {}],
    [{}, {}],
  ])('a suggestion that arrives names the dashboard it changes with its version, or not at all: %j', (sent, kept) => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    handle(frame('RUN_STARTED', { runId: 'r' }));
    handle(frame('CUSTOM', { runId: 'r', name: 'dashboard_proposed', value: { proposalId: 'dpr_1', definition: { title: 'A' }, ...sent } }));
    const [part] = spies.onParts.mock.lastCall![0].filter((one: { type: string }) => one.type === 'dashboard_proposal');
    expect(part).toEqual({ type: 'dashboard_proposal', proposalId: 'dpr_1', definition: { title: 'A' }, runId: 'r', ...kept });
  });

  it('resets the text buffer on a new TEXT_MESSAGE_START', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'first turn' }));
    handle(frame('TEXT_MESSAGE_END'));
    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'second' }));

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: 'second',
      accumulated: 'second',
      citations: [],
    });
  });

  it('ignores TEXT_MESSAGE_CONTENT with an empty/missing delta', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', {}));

    expect(spies.onChunk).not.toHaveBeenCalled();
  });

  it('applies STATE_DELTA citations/normalizedAnswer patches and re-emits an onChunk', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const citations = [{ id: 'c1' }];

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'The answer is 42.' }));
    handle(
      frame('STATE_DELTA', {
        delta: [
          { op: 'replace', path: '/citations', value: citations },
          { op: 'replace', path: '/normalizedAnswer', value: 'The answer is 42.' },
        ],
      }),
    );

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: 'The answer is 42.',
      citations,
    });
  });

  it('CITESTREAM: a durable run\'s live answer delta makes a streamed citation resolvable before the run ends', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const first = 'The Q3 launch moves to May [source](ref1) ';
    const numbered = 'The Q3 launch moves to May [1](/record/r1/preview#blockIndex=0) ';
    const citations = [{ chunkIndex: 1, content: 'The Q3 launch moves to May.', metadata: { recordId: 'r1' } }];
    const delta = (normalizedAnswer: string, rawLength: number) =>
      frame('STATE_DELTA', {
        delta: [
          { op: 'replace', path: '/citations', value: citations },
          { op: 'replace', path: '/normalizedAnswer', value: normalizedAnswer },
          { op: 'replace', path: '/rawLength', value: rawLength },
        ],
      });

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: first }));
    // The projector's live answer delta: rawLength is the text this message has shown so far.
    handle(delta(numbered, first.length));
    // A citation shows once the sentence goes on past it, so its chip never changes; its sources come with the delta.
    expect(spies.onChunk).toHaveBeenLastCalledWith({ chunk: '', accumulated: 'The Q3 launch moves to May ', citations });

    const tail = 'and the budget is unchanged.';
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: tail }));
    // The sentence goes on: the numbered citation is resolvable before the run ends.
    expect(spies.onChunk).toHaveBeenLastCalledWith({ chunk: tail, accumulated: numbered + tail, citations });
    handle(frame('TEXT_MESSAGE_END'));
    // Closing the turn keeps the numbered text and its sources.
    handle(delta(numbered + tail, (first + tail).length));

    expect(spies.onChunk).toHaveBeenLastCalledWith({ chunk: '', accumulated: numbered + tail, citations });
    expect(spies.onComplete).not.toHaveBeenCalled();
  });

  it('does not shrink the visible buffer when normalizedAnswer lags behind the raw stream', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'The answer is forty-two.' }));
    handle(
      frame('STATE_DELTA', {
        delta: [{ op: 'replace', path: '/normalizedAnswer', value: 'The answer is' }],
      }),
    );

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: 'The answer is forty-two.',
      citations: [],
    });
  });

  it('adopts normalizedAnswer when rawLength covers the full textBuffer (ref-stripped text)', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START'));
    // Raw LLM output includes a ref citation pattern
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'Here is the answer [source](ref1)' }));
    // Backend normalizes: strips the unresolved ref, but reports the raw
    // buffer length so the frontend knows the normalization is current.
    handle(
      frame('STATE_DELTA', {
        delta: [
          { op: 'replace', path: '/normalizedAnswer', value: 'Here is the answer' },
          { op: 'replace', path: '/rawLength', value: 33 },
        ],
      }),
    );

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: 'Here is the answer',
      citations: [],
    });
  });

  it('strips the streaming Confidence trailer via rawLength even though TEXT_MESSAGE_CONTENT still carries it', () => {
    // AG-UI TEXT_MESSAGE_CONTENT is append-only (raw LLM tokens). The
    // backend strips `---\nConfidence: High` into STATE_DELTA.normalizedAnswer
    // and reports rawLength so we can adopt the shorter cleaned text.
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const body = 'I found two Jira tickets.';

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: body }));
    handle(
      frame('STATE_DELTA', {
        delta: [
          { op: 'replace', path: '/normalizedAnswer', value: body },
          { op: 'replace', path: '/rawLength', value: body.length },
        ],
      }),
    );

    const trailerParts = ['---\n', 'Confidence', ':', ' High'];
    let raw = body;
    for (const part of trailerParts) {
      raw += part;
      handle(frame('TEXT_MESSAGE_CONTENT', { delta: part }));
      handle(
        frame('STATE_DELTA', {
          delta: [
            { op: 'replace', path: '/normalizedAnswer', value: body },
            { op: 'replace', path: '/rawLength', value: raw.length },
            ...(part === ' High'
              ? [{ op: 'replace' as const, path: '/confidence', value: 'High' }]
              : []),
          ],
        }),
      );
    }

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: body,
      citations: [],
      // The trailer is stripped from the text, and the confidence it carried is
      // surfaced as a field — this case sends /confidence in its final
      // STATE_DELTA, so the handler is expected to pass it through.
      confidence: 'High',
    });
  });

  it('keeps adopting normalizedAnswer after citation resolution lengthens the text', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START'));
    // Raw LLM output: 'Check this [source](ref1) ok'
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'Check this [source](ref1) ok' }));
    // Backend resolves the citation to a long URL, making normalizedAnswer LONGER
    const resolved = 'Check this [1](https://example.com/very/long/record/path/preview#blockIndex=5) ok';
    handle(
      frame('STATE_DELTA', {
        delta: [
          { op: 'replace', path: '/normalizedAnswer', value: resolved },
          { op: 'replace', path: '/rawLength', value: 28 },
        ],
      }),
    );
    // normalizedAnswer adopted (longer than raw)
    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: resolved,
      citations: [],
    });

    // Next tokens arrive — textBuffer is now the longer resolved text + new delta
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: ' and more' }));
    handle(
      frame('STATE_DELTA', {
        delta: [
          { op: 'replace', path: '/normalizedAnswer', value: resolved + ' and more' },
          { op: 'replace', path: '/rawLength', value: 37 },
        ],
      }),
    );
    // Guard must still pass: rawLength (37) >= rawTextReceived (37)
    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: resolved + ' and more',
      citations: [],
    });
  });

  it('ignores STATE_DELTA ops with an unrecognized path', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('STATE_DELTA', { delta: [{ op: 'replace', path: '/unknown', value: 'x' }] }));

    expect(spies.onChunk).toHaveBeenLastCalledWith({ chunk: '', accumulated: '', citations: [] });
  });

  it('routes STATE_DELTA add /artifacts/- ops to onArtifact, not onChunk', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const artifact = { fileName: 'report.pdf', mimeType: 'application/pdf', downloadUrl: '/x' };

    handle(frame('STATE_DELTA', { delta: [{ op: 'add', path: '/artifacts/-', value: artifact }] }));

    expect(spies.onArtifact).toHaveBeenCalledWith(artifact);
    // No text/citation ops in this frame -- must not fire a spurious onChunk.
    expect(spies.onChunk).not.toHaveBeenCalled();
  });

  it('splits a mixed STATE_DELTA into onArtifact for the add op and onChunk for the replace ops', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const artifact = { fileName: 'report.pdf', mimeType: 'application/pdf', downloadUrl: '/x' };

    handle(
      frame('STATE_DELTA', {
        delta: [
          { op: 'add', path: '/artifacts/-', value: artifact },
          { op: 'replace', path: '/normalizedAnswer', value: 'done' },
        ],
      }),
    );

    expect(spies.onArtifact).toHaveBeenCalledWith(artifact);
    expect(spies.onChunk).toHaveBeenLastCalledWith({ chunk: '', accumulated: 'done', citations: [] });
  });

  it('forwards REASONING_MESSAGE_CONTENT deltas as onReasoning with done:false', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('REASONING_MESSAGE_CONTENT', { delta: 'thinking...' }));

    expect(spies.onReasoning).toHaveBeenCalledWith({ delta: 'thinking...', done: false });
  });

  it('marks the reasoning turn complete on REASONING_END', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('REASONING_END'));

    expect(spies.onReasoning).toHaveBeenCalledWith({ delta: '', done: true });
  });

  it('ignores an empty REASONING_MESSAGE_CONTENT delta', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('REASONING_MESSAGE_CONTENT', {}));

    expect(spies.onReasoning).not.toHaveBeenCalled();
  });

  it('surfaces sub-agent delegation via STEP_STARTED as an onStatus update', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('STEP_STARTED', { stepName: 'sub_agent:internal_exploration_agent' }));

    expect(spies.onStatus).toHaveBeenCalledWith({
      status: 'executing',
      message: 'Delegating to internal_exploration_agent…',
    });
  });

  it('QAFIX-8: a code task hand-off names its engine, never the role id', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('STEP_STARTED', { stepName: 'sub_agent:pipeshub-subagent', childEngine: 'codex' }));
    handle(frame('STEP_STARTED', { stepName: 'sub_agent:pipeshub-subagent', childEngine: 'claude_code' }));

    expect(spies.onStatus.mock.calls.map(([s]) => s.message)).toEqual(['Delegating to Codex…', 'Delegating to Claude Code…']);
  });

  it('ignores STEP_STARTED for non sub-agent steps', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('STEP_STARTED', { stepName: 'some_other_step' }));

    expect(spies.onStatus).not.toHaveBeenCalled();
  });

  it('surfaces TOOL_CALL_START as an executing status message', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { toolCallName: 'jira_search' }));

    expect(spies.onStatus).toHaveBeenCalledWith({ status: 'executing', message: 'Using Jira search…' });
  });

  it('restores Thinking status on TEXT_MESSAGE_END so the UI is not idle between narration and the next tool', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Regenerating the PDF.' }));
    spies.onStatus.mockClear();
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));

    expect(spies.onStatus).toHaveBeenCalledWith({ status: 'calling_llm', message: 'Thinking…' });
  });

  it('keeps TOOL_CALL_START status present-tense even when displayName is past-tense', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', {
      toolCallName: 'run_code',
      displayName: 'Ran code',
      toolCallId: 'call-1',
    }));

    expect(spies.onStatus).toHaveBeenCalledWith({ status: 'executing', message: 'Running code…' });
  });

  it('restores Thinking status after TOOL_CALL_RESULT while waiting for the next LLM turn', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'run_code' }));
    spies.onStatus.mockClear();
    handle(frame('TOOL_CALL_RESULT', {
      runId: 'root',
      toolCallId: 'call-1',
      content: 'ok',
      status: 'completed',
    }));

    expect(spies.onStatus).toHaveBeenCalledWith({ status: 'calling_llm', message: 'Thinking…' });
  });

  it('spells every status line with one ellipsis character, and thinking in the same words as the idle line', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('STATE_SNAPSHOT', { snapshot: { status: 'starting' } }));
    handle(frame('STATE_SNAPSHOT', { snapshot: { status: 'calling_llm' } }));
    handle(frame('STATE_SNAPSHOT', { snapshot: { status: 'running_tool' } }));
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'c1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'c1', content: 'ok', status: 'completed' }));
    handle(frame('STEP_STARTED', { stepName: 'sub_agent:researcher' }));

    const messages = spies.onStatus.mock.calls.map(([update]: [{ message: string }]) => update.message);
    expect(messages).toEqual(['Thinking…', 'Thinking…', 'Executing tool…', 'Using Jira search…', 'Thinking…', 'Delegating to researcher…']);
    expect(messages.some((m: string) => m.includes('...'))).toBe(false);
  });

  it('routes CUSTOM conversation_created to onConnected', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'c1' } }));

    expect(spies.onConnected).toHaveBeenCalledWith({ conversationId: 'c1' });
  });

  it('routes CUSTOM ask_user_question to onAskUserQuestion', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const toolData = { name: 'ask_user_question', questions: [] };

    handle(frame('CUSTOM', { name: 'ask_user_question', value: { status: 'success', toolData } }));

    expect(spies.onAskUserQuestion).toHaveBeenCalledWith({ status: 'success', toolData });
  });

  it('routes a CUSTOM event it has no callback for to onCustomEvent', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const value = { id: 'd1', name: 'Something new' };

    handle(frame('CUSTOM', { name: 'something_new', value }));

    expect(spies.onCustomEvent).toHaveBeenCalledWith('something_new', value);
  });

  it('routes CUSTOM artifact to onArtifact', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const artifact = { fileName: 'report.pdf', mimeType: 'application/pdf', downloadUrl: '/x' };

    handle(frame('CUSTOM', { name: 'artifact', value: artifact }));

    expect(spies.onArtifact).toHaveBeenCalledWith(artifact);
  });

  it('ignores an unrecognized CUSTOM name', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('CUSTOM', { name: 'something_else', value: {} }));

    expect(spies.onConnected).not.toHaveBeenCalled();
    expect(spies.onAskUserQuestion).not.toHaveBeenCalled();
    expect(spies.onArtifact).not.toHaveBeenCalled();
  });

  it('calls onComplete and flips tracking.receivedComplete on a root RUN_FINISHED', () => {
    const { callbacks, spies } = makeCallbacks();
    const tracking: AGUIStreamTracking = { receivedComplete: false };
    const handle = createAGUIEventHandler(callbacks, tracking);
    const result = { conversation: { id: 'c1' }, recordsUsed: 1 };

    handle(frame('RUN_FINISHED', { result }));

    expect(tracking.receivedComplete).toBe(true);
    expect(spies.onComplete).toHaveBeenCalledWith(result);
  });

  it('ignores a nested (sub-agent) RUN_FINISHED carrying a parentRunId', () => {
    const { callbacks, spies } = makeCallbacks();
    const tracking: AGUIStreamTracking = { receivedComplete: false };
    const handle = createAGUIEventHandler(callbacks, tracking);

    handle(frame('RUN_FINISHED', { parentRunId: 'root-run', result: { answer: 'nested' } }));

    expect(tracking.receivedComplete).toBe(false);
    expect(spies.onComplete).not.toHaveBeenCalled();
  });

  it('does not call onComplete when a root RUN_FINISHED carries no result', () => {
    const { callbacks, spies } = makeCallbacks();
    const tracking: AGUIStreamTracking = { receivedComplete: false };
    const handle = createAGUIEventHandler(callbacks, tracking);

    handle(frame('RUN_FINISHED', {}));

    expect(tracking.receivedComplete).toBe(true);
    expect(spies.onComplete).not.toHaveBeenCalled();
  });

  it('calls onError on a root RUN_ERROR', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_ERROR', { message: 'Agent crashed' }));

    expect(spies.onError).toHaveBeenCalledTimes(1);
    const errorArg = spies.onError.mock.calls[0][0] as Error;
    expect(errorArg.message).toBe('Agent crashed');
  });

  it('passes on the code and details of a root RUN_ERROR', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const details = { agentId: 'a-1', serviceAccount: false, servers: [{ instanceId: 'inst-1', problem: 'not_connected' }] };

    handle(frame('RUN_ERROR', { message: 'Connect GitHub', code: 'mcp_server_config_missing', details }));

    const errorArg = spies.onError.mock.calls[0][0] as ChatStreamError;
    expect(errorArg).toBeInstanceOf(ChatStreamError);
    expect(errorArg.message).toBe('Connect GitHub');
    expect(errorArg.code).toBe('mcp_server_config_missing');
    expect(errorArg.details).toEqual(details);
  });

  it('falls back to a generic message when RUN_ERROR carries no message', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_ERROR', {}));

    const errorArg = spies.onError.mock.calls[0][0] as Error;
    expect(errorArg.message).toBe('Stream ended with an error');
  });

  it('ignores a nested (sub-agent) RUN_ERROR carrying a parentRunId', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_ERROR', { parentRunId: 'root-run', message: 'tool crashed' }));

    expect(spies.onError).not.toHaveBeenCalled();
  });

  it('treats a root RUN_ERROR with code "abort" as a stop, not an error', () => {
    const { callbacks, spies } = makeCallbacks();
    const tracking: AGUIStreamTracking = { receivedComplete: false };
    const handle = createAGUIEventHandler(callbacks, tracking);

    handle(frame('RUN_ERROR', { code: 'abort', message: 'Stream aborted' }));

    expect(spies.onError).not.toHaveBeenCalled();
    // Left unset so the stream closer still ends a turn nobody stopped.
    expect(tracking.receivedError).toBeFalsy();
  });

  it('marks tracking.receivedError on a root RUN_ERROR it reports', () => {
    const { callbacks } = makeCallbacks();
    const tracking: AGUIStreamTracking = { receivedComplete: false };
    const handle = createAGUIEventHandler(callbacks, tracking);

    handle(frame('RUN_ERROR', { message: 'Agent crashed' }));

    expect(tracking.receivedError).toBe(true);
  });

  it('silently ignores unmapped event types (e.g. RUN_STARTED, STATE_SNAPSHOT)', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_STARTED', { runId: 'r1' }));
    handle(frame('STATE_SNAPSHOT', { snapshot: {} }));

    Object.values(spies).forEach((spy) => expect(spy).not.toHaveBeenCalled());
  });

  it('reports a progress STATE_SNAPSHOT as a status, not as the final answer', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('STATE_SNAPSHOT', { snapshot: { status: 'calling_llm' } }));

    expect(spies.onStatus).toHaveBeenCalledWith({ status: 'calling_llm', message: 'Thinking…' });
    expect(spies.onAnswerFinal).not.toHaveBeenCalled();
  });

  it("shows an MCP server's progress on the running tool", () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const running = { status: 'running_tool', current_tool: 'mcp_jira_search' };

    handle(frame('STATE_SNAPSHOT', { snapshot: { ...running, progress: 3, total: 10 } }));
    handle(frame('STATE_SNAPSHOT', { snapshot: { ...running, progress: 0.25, total: 1 } }));
    handle(frame('STATE_SNAPSHOT', { snapshot: { ...running, progress: 3, total: 10, progress_message: 'Reading page 3' } }));
    handle(frame('STATE_SNAPSHOT', { snapshot: { ...running, progress: 7 } }));

    const messages = spies.onStatus.mock.calls.map(([update]: [{ message: string }]) => update.message);
    const label = messages[3];
    expect(label.endsWith('…')).toBe(true);
    expect(messages.slice(0, 3)).toEqual([`${label} 3/10`, `${label} 25%`, `${label} Reading page 3`]);
    // A status carrying the tool's own progress is marked so the timeline keeps it in view.
    const statuses = spies.onStatus.mock.calls.map(([update]: [{ status: string }]) => update.status);
    expect(statuses).toEqual(['tool_progress', 'tool_progress', 'tool_progress', 'running_tool']);
  });

  it('reports `snapshot.final` as the settled answer and emits no progress status', () => {
    // Guards the "Thinking…" watchdog in streaming.ts: this snapshot is what
    // retires it, and it arrives while Node still withholds RUN_FINISHED.
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('STATE_SNAPSHOT', { snapshot: { final: true, conversation: {} } }));

    expect(spies.onAnswerFinal).toHaveBeenCalledTimes(1);
    expect(spies.onStatus).not.toHaveBeenCalled();
  });

  it('reports the settled answer on a root RUN_FINISHED before completing', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_FINISHED', { runId: 'r1', result: { conversation: {} } }));

    expect(spies.onAnswerFinal).toHaveBeenCalledTimes(1);
    expect(spies.onComplete).toHaveBeenCalledTimes(1);
  });

  it('does not report a settled answer on a child RUN_FINISHED', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_FINISHED', { runId: 'child', parentRunId: 'root' }));

    expect(spies.onAnswerFinal).not.toHaveBeenCalled();
  });

  it('falls back to event.event when data is missing a type field', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle({ event: 'TEXT_MESSAGE_START', data: undefined });
    handle({ event: 'TEXT_MESSAGE_CONTENT', data: { delta: 'hi' } });

    expect(spies.onChunk).toHaveBeenCalledWith({ chunk: 'hi', accumulated: 'hi', citations: [] });
  });
});

describe('createAGUIEventHandler — live agent-activity parts timeline', () => {
  it('builds a text part from TEXT_MESSAGE_START/CONTENT and emits it via onParts', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Hel' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'lo' }));

    expect(spies.onParts).toHaveBeenLastCalledWith([
      { type: 'text', content: 'Hello', runId: 'root' },
    ]);
  });

  it('builds a reasoning part from REASONING_MESSAGE_START/CONTENT', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('REASONING_MESSAGE_START', { runId: 'root' }));
    handle(frame('REASONING_MESSAGE_CONTENT', { runId: 'root', delta: 'thinking...' }));

    expect(spies.onParts).toHaveBeenLastCalledWith([
      { type: 'reasoning', content: 'thinking...', runId: 'root' },
    ]);
  });

  it('builds a tool_call part across START/ARGS/RESULT with status and truncated preview', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_ARGS', { runId: 'root', toolCallId: 'call-1', delta: '{"q":"bug"}' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'call-1', content: '3 issues', status: 'completed' }));

    expect(spies.onParts).toHaveBeenLastCalledWith([
      {
        type: 'tool_call',
        toolCallId: 'call-1',
        toolName: 'jira_search',
        status: 'completed',
        runId: 'root',
        args: '{"q":"bug"}',
        resultPreview: '3 issues',
      },
    ]);
  });

  it('takes the args from argsPreview, the text the saved part keeps, not the whole delta', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const query = `SELECT id FROM users WHERE active = true${' AND x = 1'.repeat(300)}`;
    const argsPreview = JSON.stringify({ query: `${query.slice(0, 1200)}… [truncated, 1200 of ${query.length} chars]` });

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'sql__execute_sql_query' }));
    handle(frame('TOOL_CALL_ARGS', { runId: 'root', toolCallId: 'call-1', delta: JSON.stringify({ query }), argsPreview }));

    expect(spies.onParts.mock.calls.at(-1)?.[0][0].args).toBe(argsPreview);
  });

  it('cuts the delta to 2000 characters from a server that sends no argsPreview', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'x' }));
    handle(frame('TOOL_CALL_ARGS', { runId: 'root', toolCallId: 'call-1', delta: JSON.stringify({ q: 'z'.repeat(5000) }) }));

    expect(spies.onParts.mock.calls.at(-1)?.[0][0].args).toHaveLength(2000);
  });

  it('keeps up to 2000 characters of the result preview, matching the server cap', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'x' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'call-1', content: 'z'.repeat(5000), status: 'completed' }));

    const lastCall = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastCall[0].resultPreview).toHaveLength(2000);
  });

  it('builds tool_call part with argsSummary and resultSummary when present', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_ARGS', {
      runId: 'root', toolCallId: 'call-1', delta: '{"q":"bug"}', argsSummary: "Searched for 'bug'",
    }));
    handle(frame('TOOL_CALL_RESULT', {
      runId: 'root', toolCallId: 'call-1', content: '3 issues', status: 'completed', resultSummary: 'Found 3 issues',
      resultView: { kind: 'records', columns: ['Key'], rows: [{ cells: ['PA-1'] }], total: 3 },
    }));

    const lastCall = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastCall[0].argsSummary).toBe("Searched for 'bug'");
    expect(lastCall[0].resultSummary).toBe('Found 3 issues');
    // Kept as sent, like a saved part; the card checks it.
    expect(lastCall[0].resultView).toEqual({ kind: 'records', columns: ['Key'], rows: [{ cells: ['PA-1'] }], total: 3 });
  });

  it('tool_call part omits summaries when wire fields are absent', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_ARGS', { runId: 'root', toolCallId: 'call-1', delta: '{"q":"bug"}' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'call-1', content: '3 issues', status: 'completed' }));

    expect(spies.onParts).toHaveBeenLastCalledWith([
      {
        type: 'tool_call',
        toolCallId: 'call-1',
        toolName: 'jira_search',
        status: 'completed',
        runId: 'root',
        args: '{"q":"bug"}',
        resultPreview: '3 issues',
      },
    ]);
    const lastCall = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastCall[0].argsSummary).toBeUndefined();
    expect(lastCall[0].resultSummary).toBeUndefined();
  });

  it('tool_call part ignores non-string summary values', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_ARGS', { runId: 'root', toolCallId: 'call-1', delta: '{"q":"bug"}', argsSummary: 42 }));
    handle(frame('TOOL_CALL_RESULT', {
      runId: 'root', toolCallId: 'call-1', content: '3 issues', status: 'completed', resultSummary: null,
    }));

    const lastCall = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastCall[0].argsSummary).toBeUndefined();
    expect(lastCall[0].resultSummary).toBeUndefined();
  });

  it('defaults a missing TOOL_CALL_RESULT status to completed', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'call-1', content: 'done' }));

    const lastCall = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastCall[0].status).toBe('completed');
  });

  it('drops a TOOL_CALL_RESULT with no matching open tool call (no part created)', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'no-such-call', content: 'orphaned' }));

    expect(spies.onParts).toHaveBeenLastCalledWith([]);
  });

  it('nests child run activity under a sub_agent part keyed by the preceding STEP_STARTED role', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_STARTED', { runId: 'root' }));
    handle(frame('STEP_STARTED', { runId: 'root', stepName: 'sub_agent:internal_exploration_agent' }));
    handle(frame('RUN_STARTED', { runId: 'child-1', parentRunId: 'root' }));
    handle(frame('TEXT_MESSAGE_START', { runId: 'child-1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'child-1', delta: 'delegate answer' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastParts).toEqual([
      {
        type: 'sub_agent',
        runId: 'child-1',
        roleName: 'internal_exploration_agent',
        status: 'running',
        parts: [{ type: 'text', content: 'delegate answer', runId: 'child-1' }],
      },
    ]);
  });

  it('closes the sub_agent container on a child RUN_FINISHED without affecting root parts', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_STARTED', { runId: 'root' }));
    handle(frame('STEP_STARTED', { runId: 'root', stepName: 'sub_agent:explorer' }));
    handle(frame('RUN_STARTED', { runId: 'child-1', parentRunId: 'root' }));
    handle(frame('RUN_FINISHED', { runId: 'child-1', parentRunId: 'root' }));
    handle(frame('TEXT_MESSAGE_START', { runId: 'root' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'root answer' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastParts).toEqual([
      { type: 'sub_agent', runId: 'child-1', roleName: 'explorer', status: 'completed', parts: [] },
      { type: 'text', content: 'root answer', runId: 'root' },
    ]);
    // A child RUN_FINISHED must not be mistaken for the stream's own completion.
    expect(spies.onComplete).not.toHaveBeenCalled();
  });

  it('WP62-ERR-4: a child RUN_ERROR keeps its machine errorType on the row and never shows its message as an error', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_STARTED', { runId: 'root' }));
    handle(frame('STEP_STARTED', { runId: 'root', stepName: 'sub_agent:explorer' }));
    handle(frame('RUN_STARTED', { runId: 'child-1', parentRunId: 'root' }));
    handle(
      frame('RUN_ERROR', {
        runId: 'child-1',
        parentRunId: 'root',
        message: 'This sub-task reached its spending limit and was stopped.',
        code: 'agent_error',
        errorType: 'budget_exhausted',
      }),
    );

    expect(spies.onParts.mock.calls.at(-1)?.[0]).toEqual([
      { type: 'sub_agent', runId: 'child-1', roleName: 'explorer', status: 'failed', parts: [], errorType: 'budget_exhausted' },
    ]);
    expect(spies.onError).not.toHaveBeenCalled();
  });

  it('UI-1 (K-L): a durable deep run’s child frames nest each sub-agent under the parent', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const snapshot = (runId: string, status: string) =>
      frame('STATE_SNAPSHOT', {
        runId,
        snapshot: { run_id: runId, parent_run_id: 'root', role_name: 'pipeshub-subagent', status },
      });

    // What Node projects from `child.spawned` / `child.completed` on the parent's stream.
    handle(frame('RUN_STARTED', { threadId: 'conv-1', runId: 'root' }));
    handle(frame('STEP_STARTED', { stepName: 'sub_agent:pipeshub-subagent-jira', runId: 'root' }));
    handle(frame('RUN_STARTED', { threadId: 'conv-1', runId: 'child-1', parentRunId: 'root' }));
    handle(snapshot('child-1', 'running'));
    handle(frame('STEP_STARTED', { stepName: 'sub_agent:pipeshub-subagent-confluence', runId: 'root' }));
    handle(frame('RUN_STARTED', { threadId: 'conv-1', runId: 'child-2', parentRunId: 'root' }));
    handle(snapshot('child-2', 'running'));
    handle(snapshot('child-1', 'completed'));
    handle(frame('RUN_FINISHED', { runId: 'child-1', parentRunId: 'root' }));
    handle(frame('STEP_FINISHED', { stepName: 'sub_agent:pipeshub-subagent-jira', runId: 'root' }));
    handle(snapshot('child-2', 'failed'));
    handle(frame('RUN_ERROR', { runId: 'child-2', parentRunId: 'root', message: 'auth_error', code: 'agent_error' }));

    expect(spies.onParts.mock.calls.at(-1)?.[0]).toEqual([
      { type: 'sub_agent', runId: 'child-1', roleName: 'pipeshub-subagent-jira', status: 'completed', parts: [] },
      { type: 'sub_agent', runId: 'child-2', roleName: 'pipeshub-subagent-confluence', status: 'failed', parts: [] },
    ]);
    // A child's ending is not the run's.
    expect(spies.onError).not.toHaveBeenCalled();
    expect(spies.onComplete).not.toHaveBeenCalled();
  });

  it('emits a new array reference on every parts update', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'a' }));
    const first = spies.onParts.mock.calls.at(-1)?.[0];
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'b' }));
    const second = spies.onParts.mock.calls.at(-1)?.[0];

    expect(first).not.toBe(second);
  });

  it('keeps the approval card details on a call left waiting for approval', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const approval = {
      approvalId: 'ap-1', instanceId: 'inst-1', serverName: 'Jira', toolName: 'create_issue',
      canAlwaysAllow: true, expiresAt: 1_900_000_000_000, arguments: { title: 'Bug' },
    };

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'mcp_jira_create_issue' }));
    handle(frame('TOOL_CALL_RESULT', {
      runId: 'root', toolCallId: 'call-1', content: 'Waiting for your approval', status: 'awaiting_approval', approval,
    }));

    const [part] = spies.onParts.mock.calls.at(-1)?.[0];
    expect(part.status).toBe('awaiting_approval');
    expect(part.approval).toMatchObject({ approvalId: 'ap-1', serverName: 'Jira', arguments: { title: 'Bug' } });
  });

  it("keeps why an approved call didn't run, so the card can say so", () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'c1', toolCallName: 'mcp_jira_create_issue', approvalAnswer: 'allowed', approvalReason: 'access_lost' }));
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'c2', toolCallName: 'jira_search', approvalReason: 'made_up' }));

    const parts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(parts.map((p: { approvalReason?: string }) => p.approvalReason)).toEqual(['access_lost', undefined]);
  });

  it('marks the call a person approved', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'approved_1', toolCallName: 'mcp_jira_create_issue', approved: true }));
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-2', toolCallName: 'search' }));

    const parts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(parts.map((p: { approved?: boolean }) => p.approved)).toEqual([true, undefined]);
  });

  it('marks a call that was let through after its start, without saying that anyone answered a card', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'c1', toolCallName: 'jira_create_issue' }));
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'c2', toolCallName: 'search' }));
    handle(frame('CUSTOM', { runId: 'root', name: 'tool_call_allowed', value: { toolCallId: 'c1', toolCallName: 'jira_create_issue' } }));
    handle(frame('CUSTOM', { runId: 'root', name: 'tool_call_allowed', value: { toolCallId: 'unknown' } }));
    handle(frame('CUSTOM', { runId: 'root', name: 'tool_call_allowed', value: null }));

    const parts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(parts.map((p: { approved?: boolean }) => p.approved)).toEqual([true, undefined]);
    expect(parts.some((p: { approvalAnswer?: string }) => p.approvalAnswer !== undefined)).toBe(false);
  });

  it('ignores approval details on a call that ran, and malformed ones', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'x' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'call-1', content: 'ok', status: 'completed', approval: { approvalId: 'ap-1' } }));
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-2', toolCallName: 'y' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'call-2', content: 'wait', status: 'awaiting_approval', approval: { approvalId: 'ap-2' } }));

    const parts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(parts.map((p: { approval?: unknown }) => p.approval)).toEqual([undefined, undefined]);
  });
});

describe('createAGUIEventHandler — root-run guards (child events do not leak into main chat)', () => {
  function registerChildRun(handle: (event: SSEEvent) => void, childRunId = 'child-1'): void {
    handle(frame('RUN_STARTED', { runId: 'root' }));
    handle(frame('STEP_STARTED', { runId: 'root', stepName: 'sub_agent:explorer' }));
    handle(frame('RUN_STARTED', { runId: childRunId, parentRunId: 'root' }));
  }

  it('does not reset textBuffer on a child TEXT_MESSAGE_START', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'hello' }));
    registerChildRun(handle);
    handle(frame('TEXT_MESSAGE_START', { runId: 'child-1' }));

    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: ' world' }));

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: ' world',
      accumulated: 'hello world',
      citations: [],
    });
  });

  it('does not call onChunk for a child TEXT_MESSAGE_CONTENT', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    registerChildRun(handle);
    handle(frame('TEXT_MESSAGE_START', { runId: 'child-1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'child-1', delta: 'delegate says hi' }));

    expect(spies.onChunk).not.toHaveBeenCalled();

    handle(frame('TEXT_MESSAGE_START', { runId: 'root' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'root says hi' }));

    expect(spies.onChunk).toHaveBeenCalledWith({
      chunk: 'root says hi',
      accumulated: 'root says hi',
      citations: [],
    });
  });

  it('does not call onReasoning for a child REASONING_MESSAGE_CONTENT', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    registerChildRun(handle);
    handle(frame('REASONING_MESSAGE_CONTENT', { runId: 'child-1', delta: 'child thinking' }));

    expect(spies.onReasoning).not.toHaveBeenCalled();

    handle(frame('REASONING_MESSAGE_CONTENT', { runId: 'root', delta: 'root thinking' }));

    expect(spies.onReasoning).toHaveBeenCalledWith({ delta: 'root thinking', done: false });
  });

  it('still surfaces child text in the parts timeline (accordion) while leaving onChunk untouched', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    registerChildRun(handle);
    handle(frame('TEXT_MESSAGE_START', { runId: 'child-1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'child-1', delta: 'delegate answer' }));

    expect(spies.onChunk).not.toHaveBeenCalled();

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastParts).toEqual([
      {
        type: 'sub_agent',
        runId: 'child-1',
        roleName: 'explorer',
        status: 'running',
        parts: [{ type: 'text', content: 'delegate answer', runId: 'child-1' }],
      },
    ]);
  });
});

describe('createAGUIEventHandler — settling narration text (duplicate-text fix)', () => {
  it('settles narration text and clears the answer buffer when REASONING_MESSAGE_START follows TEXT_MESSAGE_END on root run', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Let me check that.' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));
    spies.onChunk.mockClear();

    handle(frame('REASONING_MESSAGE_START', { runId: 'root' }));

    // Buffer cleared — AnswerContent no longer mirrors the narration.
    expect(spies.onChunk).toHaveBeenCalledWith({ chunk: '', accumulated: '', citations: [] });
    // The text part is settled — filterRootParts can now show it in the timeline.
    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const textPart = lastParts.find((part: { type: string }) => part.type === 'text');
    expect(textPart).toMatchObject({ content: 'Let me check that.', settled: true });
  });

  it('settles narration text and clears the answer buffer when TOOL_CALL_START follows TEXT_MESSAGE_END on root run', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Searching Jira.' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const textPart = lastParts.find((part: { type: string }) => part.type === 'text');
    expect(textPart).toMatchObject({ content: 'Searching Jira.', settled: true });
  });

  it('settles narration text and clears the answer buffer when a new root text turn starts', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'First turn.' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));
    spies.onChunk.mockClear();

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm2' }));

    // Buffer cleared before the new turn's own deltas arrive.
    expect(spies.onChunk).toHaveBeenCalledWith({ chunk: '', accumulated: '', citations: [] });
    const partsAfterStart = spies.onParts.mock.calls.at(-1)?.[0];
    const firstTextPart = partsAfterStart.find(
      (part: { content?: string }) => part.content === 'First turn.',
    );
    expect(firstTextPart).toMatchObject({ settled: true });
  });

  it('does not settle the text part for a duplicate TEXT_MESSAGE_START (same messageId)', () => {
    // Guards against a regression: settling on a duplicate replay would
    // replace the open part's object reference and orphan the reference
    // `handleTextContent` holds for it, silently dropping later deltas
    // (see the sibling dedup-guard test for that content-accumulation check).
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'hello' }));
    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: ' again' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const textParts = lastParts.filter((part: { type: string }) => part.type === 'text');
    expect(textParts).toHaveLength(1);
    expect(textParts[0]).toMatchObject({ content: 'hello again' });
    expect(textParts[0].settled).toBeUndefined();
  });

  it('does not settle a child (sub-agent) text turn when a reasoning block starts on root', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('RUN_STARTED', { runId: 'root' }));
    handle(frame('STEP_STARTED', { runId: 'root', stepName: 'sub_agent:explorer' }));
    handle(frame('RUN_STARTED', { runId: 'child-1', parentRunId: 'root' }));
    handle(frame('TEXT_MESSAGE_START', { runId: 'child-1', messageId: 'c1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'child-1', delta: 'delegate narration' }));

    handle(frame('REASONING_MESSAGE_START', { runId: 'root' }));

    // The root answer buffer was never touched by the child's text, so no
    // clearing onChunk should fire here.
    expect(spies.onChunk).not.toHaveBeenCalled();
    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const subAgentPart = lastParts.find((part: { type: string }) => part.type === 'sub_agent');
    const childText = subAgentPart.parts.find((part: { type: string }) => part.type === 'text');
    expect(childText.settled).toBeUndefined();
  });

  it('is idempotent across multiple tool calls in the same turn (2nd TOOL_CALL_START is a no-op on the buffer)', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Checking two systems.' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }));
    spies.onChunk.mockClear();
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-2', toolCallName: 'confluence_search' }));

    // Buffer was already empty by the 2nd tool call — no extra clearing chunk.
    expect(spies.onChunk).not.toHaveBeenCalled();
    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const textPart = lastParts.find((part: { type: string }) => part.type === 'text');
    expect(textPart).toMatchObject({ settled: true });
  });

  it('emits onParts after REASONING_MESSAGE_END so the closed reasoning block is not stale', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('REASONING_MESSAGE_START', { runId: 'root' }));
    handle(frame('REASONING_MESSAGE_CONTENT', { runId: 'root', delta: 'thinking...' }));
    spies.onParts.mockClear();

    handle(frame('REASONING_MESSAGE_END', { runId: 'root' }));

    expect(spies.onParts).toHaveBeenCalledTimes(1);
  });

  it('leaves the final answer text unsettled so it renders via AnswerContent, not the timeline', () => {
    // No tool call/reasoning/new turn follows — RUN_FINISHED marks it
    // isFinal instead, which filterRootParts hides from the timeline
    // regardless of `settled`.
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'The final answer.' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));
    handle(frame('RUN_FINISHED', { runId: 'root', result: { conversation: {} } }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const textPart = lastParts.find((part: { type: string }) => part.type === 'text');
    expect(textPart).toMatchObject({ content: 'The final answer.', isFinal: true });
    expect(textPart.settled).toBeUndefined();
  });
});

describe('createAGUIEventHandler — dedup guard against duplicate events', () => {
  it('ignores a duplicate TEXT_MESSAGE_START carrying the same messageId', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'msg-1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'hello' }));
    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'msg-1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: ' again' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const textParts = lastParts.filter((part: { type: string }) => part.type === 'text');
    expect(textParts).toHaveLength(1);
    expect(textParts[0].content).toBe('hello again');

    // The duplicate start must not reset the live answer buffer either —
    // onChunk's `accumulated` should keep reflecting the full turn so far.
    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: ' again',
      accumulated: 'hello again',
      citations: [],
    });
  });

  it('ignores a duplicate TOOL_CALL_START carrying the same toolCallId', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'tc-1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'tc-1', toolCallName: 'jira_search' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const toolCallParts = lastParts.filter((part: { type: string }) => part.type === 'tool_call');
    expect(toolCallParts).toHaveLength(1);
  });
});

describe('createAGUIEventHandler — HEARTBEAT', () => {
  it('silently ignores HEARTBEAT events', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('HEARTBEAT', {}));

    Object.values(spies).forEach((spy) => expect(spy).not.toHaveBeenCalled());
  });
});

describe('createAGUIEventHandler — sub-agent status lifecycle', () => {
  function registerChildRun(handle: (event: SSEEvent) => void, childRunId = 'child-1'): void {
    handle(frame('RUN_STARTED', { runId: 'root' }));
    handle(frame('STEP_STARTED', { runId: 'root', stepName: 'sub_agent:explorer' }));
    handle(frame('RUN_STARTED', { runId: childRunId, parentRunId: 'root' }));
  }

  it('sets status to running when a sub-agent run starts', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    registerChildRun(handle);

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastParts[0].status).toBe('running');
  });

  it('sets status to completed on child RUN_FINISHED', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    registerChildRun(handle);
    handle(frame('RUN_FINISHED', { runId: 'child-1', parentRunId: 'root' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastParts[0].status).toBe('completed');
  });

  it('sets status to failed on child RUN_ERROR', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    registerChildRun(handle);
    handle(frame('RUN_ERROR', { runId: 'child-1', parentRunId: 'root', message: 'tool crashed' }));

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastParts[0].status).toBe('failed');
  });
});

describe('createAGUIEventHandler — a model call discarded mid-stream', () => {
  // The server retries a model call whose stream dropped, after telling the
  // client to take back what the failed attempt streamed.
  function streamThenDrop(handle: (event: SSEEvent) => void): void {
    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Searching.' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));
    handle(frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'tc-1', toolCallName: 'jira_search' }));
    handle(frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'tc-1', content: 'ok' }));
    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm2' }));
    handle(frame('REASONING_MESSAGE_START', { runId: 'root', messageId: 'r1' }));
    handle(frame('REASONING_MESSAGE_CONTENT', { runId: 'root', messageId: 'r1', delta: 'Think' }));
    handle(frame('REASONING_MESSAGE_END', { runId: 'root', messageId: 'r1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'The dep' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm2' }));
    handle(frame('CUSTOM', { runId: 'root', name: 'message_discarded', value: { messageId: 'm2' } }));
  }

  it('drops the discarded text and reasoning but keeps earlier turns', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    streamThenDrop(handle);

    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    expect(lastParts.map((part: { type: string }) => part.type)).toEqual(['text', 'tool_call']);
    expect(lastParts[0]).toMatchObject({ content: 'Searching.' });
    expect(spies.onChunk).toHaveBeenLastCalledWith({ chunk: '', accumulated: '', citations: [] });
  });

  it('shows the retried answer once', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    streamThenDrop(handle);
    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm3' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'The deploy broke it.' }));

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: 'The deploy broke it.',
      accumulated: 'The deploy broke it.',
      citations: [],
    });
    const lastParts = spies.onParts.mock.calls.at(-1)?.[0];
    const texts = lastParts
      .filter((part: { type: string }) => part.type === 'text')
      .map((part: { content: string }) => part.content);
    expect(texts).toEqual(['Searching.', 'The deploy broke it.']);
  });

  const patch = (normalizedAnswer: string, rawLength: number, discarded = false): SSEEvent =>
    frame('STATE_DELTA', {
      runId: 'root',
      delta: [
        { op: 'replace', path: '/citations', value: [] },
        { op: 'replace', path: '/normalizedAnswer', value: normalizedAnswer },
        { op: 'replace', path: '/rawLength', value: rawLength },
        ...(discarded ? [{ op: 'replace', path: '/discarded', value: true }] : []),
      ],
    });

  function discardWithLaggingSnapshot(handle: (event: SSEEvent) => void): void {
    handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'The dep' }));
    handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }));
    handle(frame('CUSTOM', { runId: 'root', name: 'message_discarded', value: { messageId: 'm1' } }));
    handle(patch('The dep', 7));
  }

  it('ignores a snapshot of the discarded attempt that lags behind the discard', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    discardWithLaggingSnapshot(handle);
    spies.onChunk.mockClear();
    handle(patch('The dep', 7));
    handle(patch('', 0, true));

    expect(spies.onChunk.mock.calls.map(([chunk]) => chunk.accumulated)).toEqual(['']);
  });

  it('shows an error answer that follows a discard the server did not retry', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    discardWithLaggingSnapshot(handle);
    handle(patch('', 0, true));
    handle(patch('The call to the AI model failed.', 32));

    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: 'The call to the AI model failed.',
      citations: [],
    });
  });

  it('restores the cut-off reply a discarded continuation carried', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    discardWithLaggingSnapshot(handle);
    handle(patch('Part one, ', 10, true));

    expect(spies.onChunk).toHaveBeenLastCalledWith({ chunk: '', accumulated: 'Part one, ', citations: [] });
  });

  it('FU2-4: a durable stream retracts each failed attempt and leaves only the error answer', () => {
    const { callbacks, spies } = makeCallbacks();
    const restarted = vi.fn();
    const handle = createAGUIEventHandler(callbacks, undefined, {
      replaceRestartedMessages: true,
      onMessageRestarted: restarted,
    });
    for (const id of ['m1', 'm2']) {
      handle(frame('TEXT_MESSAGE_START', { runId: 'root', messageId: id, role: 'assistant' }));
      handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'root', messageId: id, delta: 'The refund policy is' }));
      handle(frame('TEXT_MESSAGE_END', { runId: 'root', messageId: id }));
      handle(frame('CUSTOM', { runId: 'root', name: 'message_discarded', value: { messageId: id } }));
      handle(patch('', 0, true));
    }
    handle(patch('The AI model provider is not responding.', 40));

    expect(restarted).not.toHaveBeenCalled();
    const texts = (spies.onParts.mock.calls.at(-1)?.[0] ?? [])
      .filter((part: { type: string }) => part.type === 'text')
      .map((part: { content: string }) => part.content);
    expect(texts.join('')).not.toContain('The refund policy');
    expect(spies.onChunk).toHaveBeenLastCalledWith({
      chunk: '',
      accumulated: 'The AI model provider is not responding.',
      citations: [],
    });
  });
});

describe('createAGUIEventHandler — citations show once, numbered', () => {
  const tidied = (normalizedAnswer: string, rawLength: number, citations: object[] = []) =>
    frame('STATE_DELTA', {
      delta: [
        { op: 'replace', path: '/citations', value: citations },
        { op: 'replace', path: '/normalizedAnswer', value: normalizedAnswer },
        { op: 'replace', path: '/rawLength', value: rawLength },
      ],
    });
  const shown = (spies: Record<string, ReturnType<typeof vi.fn>>) =>
    (spies.onChunk.mock.calls.at(-1) as [{ accumulated: string }])[0].accumulated;

  it('shows the words as they arrive and a citation once the server has numbered it, never a provisional chip', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const first = 'Code freeze begins 10 days before each release.';
    const raw = `${first} [source](ref2)\n\nA release`;

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: `${first} ` }));
    expect(shown(spies)).toBe(`${first} `);
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: '[source](ref2)\n\nA release' }));
    // The words after the citation are not held for the server; the link itself is left out until it is numbered.
    expect(shown(spies)).toBe(`${first}\n\nA release`);

    const numbered = `${first} [1](https://h/record/r1/preview#blockIndex=0)\n\nA release`;
    handle(tidied(numbered, raw.length, [{ chunkIndex: 1 }]));
    expect(shown(spies)).toBe(numbered);
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: ' captain' }));
    expect(shown(spies)).toBe(`${numbered} captain`);
  });

  it('shows a line of code once, which the server sends whole after the tidied answer had its start', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const seen: string[] = [];
    const step = (event: SSEEvent) => {
      handle(event);
      seen.push(shown(spies));
    };
    const ahead = (text: string) => tidied(text, Array.from(text).length);
    const head = 'Here it is:\n\n```python\n';
    const line = 'total = "\u{1f389} done"  # all\n';

    handle(frame('TEXT_MESSAGE_START'));
    step(frame('TEXT_MESSAGE_CONTENT', { delta: head }));
    step(ahead(`${head}total = "\u{1f389}`));
    step(frame('TEXT_MESSAGE_CONTENT', { delta: line }));
    expect(seen.at(-1)).toBe(head + line);
    // The next line comes in two pieces: the first stands there already, the second goes on after it.
    step(ahead(`${head}${line}return tot`));
    step(frame('TEXT_MESSAGE_CONTENT', { delta: 'return ' }));
    expect(seen.at(-1)).toBe(`${head}${line}return tot`);
    step(frame('TEXT_MESSAGE_CONTENT', { delta: 'total\n' }));
    expect(seen.at(-1)).toBe(`${head}${line}return total\n`);
    for (const text of seen) expect(text.split('total = ').length).toBeLessThanOrEqual(2);
  });

  it('shows that line once also when the page reads on after a break', () => {
    const before = createAGUIEventHandler(makeCallbacks().callbacks);
    const head = 'Here it is:\n\n```python\n';
    before(frame('TEXT_MESSAGE_START'));
    before(frame('TEXT_MESSAGE_CONTENT', { delta: head }));
    before(tidied(`${head}total = 1`, `${head}total = 1`.length));

    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks, undefined, {
      resumeFrom: JSON.parse(JSON.stringify(before.checkpoint())) as ReturnType<typeof before.checkpoint>,
    });
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'total = 1 + 1\n' }));
    expect(shown(spies)).toBe(`${head}total = 1 + 1\n`);
  });

  it('goes by the words where the numbers part, as they do once the relay has taken a tag out', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const taken = '<key>'.length;
    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'or not to ' }));
    // Level with what stands here, though its number is ahead: the next words are new, also when they are the same ones.
    handle(tidied('or not to ', 'or not to '.length + taken));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'to ' }));
    expect(shown(spies)).toBe('or not to to ');
    // Made before the last words came: nothing goes back to it.
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'be' }));
    handle(tidied('or not to to ', 'or not to to '.length + taken));
    expect(shown(spies)).toBe('or not to to be');
  });

  it.each([
    ['level with it', '10', '0', '100'],
    ['ahead of it', '10', ' days', '10 days'],
  ])('and so where a citation was numbered in the same step, with the copy %s', (_where, came, next, whole) => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const numbered = 'Cost [1](https://h/record/r1/preview#blockIndex=0)\n';
    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: `Cost [source](ref1)\n${came}` }));
    // The server counts the Windows line end as two characters; the relay sent one.
    const copy = next === '0' ? came : `${came}${next}`;
    handle(tidied(`${numbered}${copy}`, `Cost [source](ref1)\r\n${copy}`.length, [{ chunkIndex: 1 }]));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: next }));
    expect(shown(spies)).toBe(`${numbered}${whole}`);
  });

  it('keeps a copy that still hides a word which could begin the confidence line from taking back what stands there', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'Rules ' }));
    handle(tidied('Rules', 'Rules Confid'.length));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'Confidential ones' }));
    expect(shown(spies)).toBe('Rules Confidential ones');
  });

  it('keeps the numbers of an answer the person went on from, whose last copy leaves the confidence line out', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const raw = 'You get 25 days [source](ref1). Ask HR for more.';
    const numbered = 'You get 25 days [1](https://h/record/r1/preview#blockIndex=0). Ask HR for more.';
    const line = '\n\nConfidence: High';
    handle(frame('TEXT_MESSAGE_START', { messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { messageId: 'm1', delta: raw }));
    handle(tidied(numbered, raw.length, [{ chunkIndex: 1 }]));
    handle(frame('TEXT_MESSAGE_CONTENT', { messageId: 'm1', delta: line }));
    handle(frame('TEXT_MESSAGE_END', { messageId: 'm1' }));
    // Its number is not the count of what came here, as when the relay has taken a tag out.
    handle(tidied(numbered, `${raw}${line}<key>`.length, [{ chunkIndex: 1 }]));
    handle(frame('CUSTOM', { name: 'user_input', value: { messageSeq: 1, content: 'and in 2025?' } }));
    const [parts] = spies.onParts.mock.calls.at(-1) as [Array<Record<string, unknown>>];
    expect(parts[0]).toMatchObject({ type: 'text', content: numbered, citations: [{ chunkIndex: 1 }] });
  });

  it('shows a group of citations only whole, so its count never changes', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const u = (n: number) => `(https://h/record/r/preview#blockIndex=${n})`;
    const seen: string[] = [];
    const record = () => seen.push(shown(spies));

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'Rules [source](ref1) [source](ref2)' }));
    record();
    handle(tidied(`Rules [1]${u(1)} [2]${u(2)}`, 'Rules [source](ref1) [source](ref2)'.length));
    record();
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: ' [source](ref3)' }));
    record();
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: '. Next rule' }));
    record();
    const whole = `Rules [1]${u(1)} [2]${u(2)} [3]${u(3)}. Next rule`;
    handle(tidied(whole, 'Rules [source](ref1) [source](ref2) [source](ref3). Next rule'.length));
    record();

    // Never one or two of the run's chips on their own: none, then all three.
    expect(seen.filter((text) => text.includes('[1]'))).toEqual([whole]);
    expect(seen.at(-2)).toBe('Rules. Next rule');
  });

  it('stops at a link still being typed, as the server cannot number half of one', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);

    handle(frame('TEXT_MESSAGE_START'));
    for (const delta of ['See ', '[Release', ' process', '](', 'ref']) {
      handle(frame('TEXT_MESSAGE_CONTENT', { delta }));
      expect(shown(spies)).toBe(delta === 'See ' ? 'See ' : 'See');
    }
  });

  it('holds back a closing line that may become the confidence trailer the server takes out', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const body = 'Two open issues.';

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: body }));
    handle(tidied(body, body.length));
    for (const delta of ['\n\n', '---', '\nConf', 'idence: Hi']) {
      handle(frame('TEXT_MESSAGE_CONTENT', { delta }));
      expect(shown(spies).trimEnd()).toBe(body);
    }
  });

  it('never stalls the words when the server does not number a citation: the citation alone waits', () => {
    vi.useFakeTimers();
    try {
      const { callbacks, spies } = makeCallbacks();
      const handle = createAGUIEventHandler(callbacks);

      handle(frame('TEXT_MESSAGE_START'));
      handle(frame('TEXT_MESSAGE_CONTENT', { delta: 'Freeze starts Monday. [source](ref2) More' }));
      expect(shown(spies)).toBe('Freeze starts Monday. More');
      vi.advanceTimersByTime(5000);
      handle(frame('TEXT_MESSAGE_CONTENT', { delta: ' text' }));
      // No raw link, and no chip that is not numbered.
      expect(shown(spies)).toBe('Freeze starts Monday. More text');
    } finally {
      vi.useRealTimers();
    }
  });

  it('counts what streamed in characters, as the server does, so an emoji does not stop it taking the tidied text', () => {
    const { callbacks, spies } = makeCallbacks();
    const handle = createAGUIEventHandler(callbacks);
    const raw = 'Shipped 🚀 [Release process](ref1)';

    handle(frame('TEXT_MESSAGE_START'));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: raw }));
    const numbered = 'Shipped 🚀 Release process [1](https://h/record/r1)';
    handle(tidied(numbered, Array.from(raw).length));
    handle(frame('TEXT_MESSAGE_CONTENT', { delta: ' next' }));
    // The numbered copy was taken: its chip shows once the sentence goes on.
    expect(shown(spies)).toBe(`${numbered} next`);
  });
});

describe('a source of the running answer is closed to the person who asked', () => {
  const says = (reason: string) =>
    frame('STATE_DELTA', { runId: 'r', delta: [{ op: 'add', path: '/answerHidden', value: { redacted: true, reason } }] });
  const running = (isResumed = false) => {
    const { callbacks, spies } = makeCallbacks();
    let handle = createAGUIEventHandler(callbacks);
    handle(frame('RUN_STARTED', { runId: 'r' }));
    handle(frame('REASONING_MESSAGE_START', { runId: 'r', messageId: 'm0' }));
    handle(frame('REASONING_MESSAGE_CONTENT', { runId: 'r', messageId: 'm0', delta: 'MARK' }));
    handle(frame('TOOL_CALL_START', { runId: 'r', toolCallId: 'c1', toolCallName: 'search' }));
    handle(frame('TOOL_CALL_ARGS', { runId: 'r', toolCallId: 'c1', delta: '{"file":"MARK.txt"}' }));
    handle(frame('STEP_STARTED', { runId: 'r', stepName: 'sub_agent:helper' }));
    handle(frame('RUN_STARTED', { runId: 'child', parentRunId: 'r' }));
    handle(frame('TEXT_MESSAGE_START', { runId: 'r', messageId: 'm1' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'r', messageId: 'm1', delta: 'MARK' }));
    handle(frame('CUSTOM', { runId: 'r', name: 'plan', value: { runId: 'r', currentTaskId: 't1', steps: [{ taskId: 't1', title: 'MARK step', status: 'in_progress' }] } }));
    handle(frame('CUSTOM', { runId: 'r', name: 'dashboard_proposed', value: { proposalId: 'dpr_1', definition: { title: 'MARK board' } } }));
    handle(frame('CUSTOM', { runId: 'r', name: 'artifact', value: { artifactId: 'f1', fileName: 'MARK-1.csv', mimeType: 'text/csv', downloadUrl: '/f1' } }));
    handle(frame('STATE_DELTA', { runId: 'r', delta: [{ op: 'add', path: '/artifacts/-', value: { artifactId: 'f2', fileName: 'MARK-2.csv', mimeType: 'text/csv', downloadUrl: '/f2' } }] }));
    handle(frame('STATE_SNAPSHOT', { runId: 'r', snapshot: { status: 'running_tool', current_tool: 'search', progress: 3, progress_message: 'MARK 3 of 10' } }));
    if (isResumed) handle = createAGUIEventHandler(callbacks, {}, { resumeFrom: JSON.parse(JSON.stringify(handle.checkpoint())) });
    /** The cards as the slot keeps them. */
    const files = () =>
      spies.onArtifact.mock.calls
        .map(([card]) => card)
        .reduce((all, card) => withArtifactCard(all, buildChatArtifact({ ...card, id: card.artifactId }), card.lifecycle), [])
        .map((card: { fileName: string }) => card.fileName);
    const shown = () => ({
      parts: spies.onParts.mock.lastCall?.[0],
      text: spies.onChunk.mock.lastCall?.[0].accumulated,
      plan: spies.onPlan.mock.lastCall?.[0].steps,
      files: files(),
      status: spies.onStatus.mock.lastCall?.[0].message,
    });
    return { handle, shown };
  };

  it.each([false, true])('takes back its words, thoughts, steps with their inputs, sub-agents, plan and file cards (resumed: %s)', (isResumed) => {
    const { handle, shown } = running(isResumed);
    expect(JSON.stringify(shown())).toContain('MARK.txt');
    expect(JSON.stringify(shown())).toContain('MARK board');
    expect(shown().plan).toHaveLength(1);
    expect(shown().files).toEqual(['MARK-1.csv', 'MARK-2.csv']);
    expect(shown().status).toContain('MARK 3 of 10');
    const nothing = { parts: [], text: '', plan: [], files: [], status: expect.not.stringContaining('MARK') };
    handle(says('no_longer_accessible'));
    expect(shown()).toEqual(nothing);
    // Nothing of it comes back with a frame that is late.
    handle(frame('TOOL_CALL_RESULT', { runId: 'r', toolCallId: 'c1', content: 'MARK' }));
    handle(frame('TEXT_MESSAGE_CONTENT', { runId: 'child', messageId: 'm2', delta: 'MARK' }));
    handle(frame('CUSTOM', { runId: 'r', name: 'dashboard_proposed', value: { proposalId: 'dpr_2', definition: { title: 'MARK board' } } }));
    expect(shown()).toEqual(nothing);
  });

  it('keeps what it shows while the access only can not be checked', () => {
    const { handle, shown } = running();
    handle(says('access_check_unavailable'));
    expect(shown().text).toBe('MARK');
    expect(shown().parts).not.toHaveLength(0);
    expect(shown().files).toHaveLength(2);
  });
});
