/**
 * EU-7 (ERR-UX): a failed call's card and the owner's activity row show the code's words naming the tool; the
 * card never shows the detail, the activity row shows it to the owner.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { DurableAgentRunHandle, MessagePart } from '@/chat/types';
import { toActivityView } from '@/chat/activity';

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn() },
  streamSSEGet: vi.fn(),
}));

import { ActivityPanelView } from '../activity-panel/activity-panel';
import { recoveredFailures } from '../../harness-errors';
import { AgentActivityTimeline, ToolCallCard } from '../message-area/agent-activity';

const RUN: DurableAgentRunHandle = { agentId: 'agent-1', sessionId: 'conv-1', runId: 'run-1' };
const DETAIL = 'ConnectError: All connection attempts failed (bolt://10.0.0.7:7687)';

afterEach(cleanup);

describe('EU-7: a failed tool call in the chat', () => {
  it('shows the code\'s words, "nothing was sent" for a write, and no detail even expanded', () => {
    const { container } = render(
      <Theme>
        <ToolCallCard
          part={{
            type: 'tool_call',
            toolCallId: 'c1',
            toolName: 'slack__send_message',
            status: 'failed',
            errorCode: 'unavailable',
            nothingSent: true,
            resultPreview: '',
          }}
        />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button'));
    expect(screen.getByTestId('tool-failure').textContent).toBe('Slack could not be reached. Nothing was sent.');
    expect(container.textContent).not.toContain('ConnectError');
  });

  it('an older saved failure with only its raw preview reads "failed", never the preview', () => {
    const { container } = render(
      <Theme>
        <ToolCallCard part={{ type: 'tool_call', toolCallId: 'c1', toolName: 'graph_lookup', status: 'failed', resultPreview: DETAIL }} />
      </Theme>,
    );
    fireEvent.click(screen.getByRole('button'));
    expect(screen.getByTestId('tool-failure').textContent).toBe('Graph lookup failed.');
    expect(container.textContent).not.toContain('ConnectError');
  });
});

describe('EU-7: the owner\'s activity panel', () => {
  it('names the failure by its code and shows the redacted detail', () => {
    const view = toActivityView({
      runId: RUN.runId,
      status: 'running',
      engine: false,
      commands: [],
      omittedCommands: 0,
      tools: [{ toolCallId: 'c1', name: 'graph_lookup', status: 'failed', failure: { code: 'timeout', detail: DETAIL } }],
      tasks: [],
      files: [],
      followups: [],
    });
    render(
      <Theme>
        <ActivityPanelView run={RUN} state={{ view, connection: 'live' }} variant="pane" onClose={vi.fn()} />
      </Theme>,
    );
    expect(screen.getByTestId('activity-tool-failure').textContent).toBe('Graph lookup did not answer in time.');
    // ACTRESULTS: the step reads in two lines; the model's detail is one click away.
    expect(screen.queryByTestId('activity-tool-detail')).toBeNull();
    fireEvent.click(screen.getByTestId('activity-tool-toggle'));
    expect(screen.getByTestId('activity-tool-detail').textContent).toContain('All connection attempts failed');
  });
});

describe('a call the agent got wrong and then made again', () => {
  const failed: MessagePart = {
    type: 'tool_call', toolCallId: 'c1', toolName: 'knowledgegraph__search_timeline', status: 'failed', errorCode: 'invalid_call',
  };
  const lookup: MessagePart = { type: 'tool_call', toolCallId: 'c2', toolName: 'knowledgegraph__search_entities', status: 'completed' };
  const again: MessagePart = { type: 'tool_call', toolCallId: 'c3', toolName: 'knowledgegraph__search_timeline', status: 'completed' };

  it('counts as recovered only for invalid_call followed by a success of the same tool', () => {
    expect([...recoveredFailures([failed, lookup, again])]).toEqual(['c1']);
    expect(recoveredFailures([failed, lookup]).size).toBe(0);
    expect(recoveredFailures([again, failed]).size).toBe(0);
    expect(recoveredFailures([{ ...failed, errorCode: 'failed' }, again]).size).toBe(0);
    expect(recoveredFailures([failed, { ...again, toolName: 'knowledgegraph__search' }]).size).toBe(0);
  });

  it('keeps its words but not in red, and the step is not drawn as failed', () => {
    const { container } = render(<Theme><AgentActivityTimeline parts={[failed, lookup, again]} /></Theme>);
    fireEvent.click(screen.getByText('Explored 3 searches'));
    // Its words and glyph say it was made again, not only its colour (WCAG 1.4.1).
    const line = screen.getByTestId('tool-failure');
    expect(line.textContent).toContain('incorrectly, then again with success');
    expect(line.textContent).not.toContain('it can try again');
    expect(container.textContent).toContain('replay');
    expect(container.innerHTML).not.toContain('var(--red-11)');
  });

  it('shows the replay glyph on its own row too, ahead of the search glyph', () => {
    const narration: MessagePart = { type: 'text', content: 'Looking it up again with the right id.' };
    const { container } = render(<Theme><AgentActivityTimeline parts={[failed, narration, again]} /></Theme>);
    expect(screen.getByTestId('tool-failure').textContent).toContain('incorrectly, then again with success');
    expect(container.textContent).toContain('replay');
  });

  it('stays red, and says it can try again, while nothing has made up for it', () => {
    const { container } = render(<Theme><AgentActivityTimeline parts={[failed, lookup]} /></Theme>);
    fireEvent.click(screen.getByText('Explored 2 searches'));
    expect(screen.getByTestId('tool-failure').textContent).toContain('incorrectly; it can try again');
    expect(container.textContent).not.toContain('replay');
    expect(container.innerHTML).toContain('var(--red-11)');
  });
});

describe('the activity panel, for a call the agent got wrong and then made again', () => {
  const tool = (toolCallId: string, name: string, status: 'failed' | 'completed', code?: string) => ({
    toolCallId, name, status, ...(code ? { failure: { code } } : {}),
  });
  const panel = (tools: ReturnType<typeof tool>[]) => {
    const view = toActivityView({
      runId: RUN.runId, status: 'completed', engine: false, commands: [], omittedCommands: 0, tools, tasks: [], files: [], followups: [],
    });
    return render(
      <Theme>
        <ActivityPanelView run={RUN} state={{ view, connection: 'live' }} variant="pane" onClose={vi.fn()} />
      </Theme>,
    );
  };

  it('keeps its words, not in red', () => {
    const { container } = panel([
      tool('c1', 'knowledgegraph__search_timeline', 'failed', 'invalid_call'),
      tool('c2', 'knowledgegraph__search_entities', 'completed'),
      tool('c3', 'knowledgegraph__search_timeline', 'completed'),
    ]);
    expect(screen.getByTestId('activity-tool-failure').textContent).toContain('incorrectly, then again with success');
    const steps = screen.getByTestId('activity-steps').textContent ?? '';
    expect(steps).toContain('Retried');
    expect(steps).not.toContain('Failed');
    expect(steps).toContain('replay');
    expect(container.innerHTML).not.toContain('var(--red-11)');
    expect(container.innerHTML).not.toContain('data-accent-color="red"');
  });

  it('is not counted as a failure of its group', () => {
    const { container } = panel([
      tool('c1', 'knowledgegraph__search_timeline', 'failed', 'invalid_call'),
      tool('c3', 'knowledgegraph__search_timeline', 'completed'),
    ]);
    expect(screen.getByTestId('activity-step-group').textContent).not.toContain('failed');
    expect(container.innerHTML).not.toContain('var(--red-11)');
  });

  it('stays red, and reads as failed, while nothing has made up for it', () => {
    const { container } = panel([tool('c1', 'knowledgegraph__search_timeline', 'failed', 'invalid_call')]);
    expect(screen.getByTestId('activity-tool-failure').textContent).toContain('incorrectly; it can try again');
    expect(screen.getByTestId('activity-steps').textContent).toContain('Failed');
    expect(container.innerHTML).toContain('var(--red-11)');
  });
});
