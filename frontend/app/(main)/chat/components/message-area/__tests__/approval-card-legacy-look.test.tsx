/**
 * The harness approval card looks and works like the legacy tool-approval card (`ToolApprovalCard`): its amber frame
 * drawn inside its own box, an icon tile and "Needs your approval" under what the call does, a countdown when the ask
 * has a deadline, "Can't be undone" for a delete, "Goes to …" for where it sends, and Allow first in its action row.
 * Its own abilities stay (Edit, "What will be sent", "Allow for this conversation", "Don't ask again" where the
 * server offers it), and what a viewer may see or decide is exactly as strict as before.
 */
import React from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { ApprovalCard } from '../approval-card';
import { goesTo } from '../../../interaction-wording';
import type { ApprovalReason, PendingApproval } from '../../../types';

const h = React.createElement;

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const flow: ApprovalReason = {
  rule: 'flow_external_write',
  sensitivity: 'unknown',
  sources: [{ title: 'Jira search', recordId: 'rec-1' }],
  moreSources: 0,
  destination: 'PST',
  conversationGrant: true,
  editable: true,
  ruleGrant: true,
};

function jira(overrides: Partial<PendingApproval> = {}): PendingApproval {
  return {
    interactionId: 'ix.approve.t3.0',
    toolCallId: 'call-3',
    toolName: 'jira__create_issue',
    displayName: 'Jira · create_issue',
    args: JSON.stringify({ summary: 'explore pipeshub as admin', project_key: 'PST', issue_type_name: 'Task' }),
    argsSummary: null,
    status: 'pending',
    errorCode: null,
    reason: flow,
    ...overrides,
  };
}

function renderCard(props: Partial<React.ComponentProps<typeof ApprovalCard>> = {}) {
  return render(
    h(
      Theme,
      null,
      h(ApprovalCard, {
        approval: jira(),
        onDecide: () => {},
        conversationChoice: true,
        editAllowed: true,
        onApproveEdited: () => {},
        active: true,
        ...props,
      }),
    ),
  );
}

describe('the harness approval card, in the legacy card’s look', () => {
  it('LOOK-1: an amber frame drawn inside its box while it waits, no ring outside it; a plain one once decided', () => {
    renderCard();
    const card = screen.getByTestId('approval-card');
    expect(card.style.border).toBe('1px solid var(--amber-a6)');
    expect(card.style.backgroundColor).toBe('var(--amber-a2)');
    expect(card.style.boxShadow).toBe('');
    cleanup();
    renderCard({ approval: jira({ status: 'approved' }) });
    const decided = screen.getByTestId('approval-card');
    expect(decided.style.border).toBe('1px solid var(--gray-a5)');
    expect(decided.getAttribute('style') ?? '').not.toMatch(/amber/);
  });

  it('LOOK-2: the header says what the call does, "Needs your approval" under it, and "Goes to" where it sends', () => {
    renderCard();
    const header = screen.getByTestId('approval-header');
    expect(within(header).getByTestId('interaction-heading').textContent).toBe('Create issue in Jira?');
    expect(within(header).getByTestId('approval-needs-you').textContent).toBe('Needs your approval');
    expect(within(header).getByTestId('approval-goes-to').textContent).toBe('Goes toPST');
    expect(screen.getByRole('region', { name: 'Create issue in Jira?' })).toBeTruthy();
  });

  it('LOOK-3: counts down when the ask has a deadline, and says nothing of time when it has none', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-10T10:00:00Z'));
    renderCard({ approval: jira({ expiresAt: '2026-12-10T10:09:00Z' }) });
    expect(screen.getByTestId('approval-needs-you').textContent).toBe('Needs your approval · expires in 9 min');
    cleanup();
    renderCard({ approval: jira({ expiresAt: '2026-12-10T10:00:30Z' }) });
    expect(screen.getByTestId('approval-needs-you').textContent).toBe('Needs your approval · expires in under a minute');
    cleanup();
    renderCard();
    expect(screen.getByTestId('approval-needs-you').textContent).toBe('Needs your approval');
  });

  it('LOOK-8: a deadline that passes while the card waits says "Expired", never "under a minute"', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-10T10:00:00Z'));
    renderCard({ approval: jira({ expiresAt: '2026-12-10T10:00:30Z' }) });
    expect(screen.getByTestId('approval-needs-you').textContent).toBe('Needs your approval · expires in under a minute');
    act(() => {
      vi.advanceTimersByTime(31_000);
    });
    expect(screen.getByTestId('approval-needs-you').textContent).toBe('Needs your approval · Expired');
    cleanup();
    renderCard({ approval: jira({ expiresAt: '2026-12-10T09:00:00Z' }) });
    expect(screen.getByTestId('approval-needs-you').textContent).toBe('Needs your approval · Expired');
  });

  it('SEC-1: an approved edit that moved the call to a lookalike host still raises the note, from the "Goes to" line', () => {
    renderCard({
      approval: jira({
        toolName: 'gmail__send_email',
        displayName: 'Gmail · send_email',
        args: JSON.stringify({ to: 'all-staff@acme.com', text: 'hi' }),
        editedArgs: JSON.stringify({ to: 'ceo@p\u0456peshub.com', text: 'hi' }),
        status: 'approved',
        reason: { ...flow, destination: 'all-staff@acme.com' },
      }),
      active: false,
    });
    expect(screen.getByTestId('approval-goes-to').textContent).toContain('xn--ppeshub-rog.com');
    expect(screen.getByTestId('interaction-heading').textContent).not.toContain('peshub');
    expect(screen.getByTestId('approval-text-check-host').textContent).toContain('xn--ppeshub-rog.com mixes alphabets');
  });

  it('LOOK-4: a delete says it can’t be undone and its Allow is red; a create says nothing of the kind', () => {
    renderCard({ approval: jira({ toolName: 'jira__delete_issue', displayName: 'Jira · delete_issue' }) });
    expect(screen.getByTestId('approval-cant-undo').textContent).toBe("Can't be undone");
    expect(screen.getByRole('button', { name: /^Allow once/ }).getAttribute('data-accent-color')).toBe('red');
    cleanup();
    renderCard({ approval: jira({ toolName: 'schedule_delete', displayName: undefined, reason: undefined, args: '{"id":"s1"}' }) });
    expect(screen.getByTestId('approval-cant-undo')).toBeTruthy();
    cleanup();
    renderCard({ approval: jira({ toolName: 'jira__remove_label' }) });
    expect(screen.queryByTestId('approval-cant-undo')).toBeNull();
    cleanup();
    renderCard();
    expect(screen.queryByTestId('approval-cant-undo')).toBeNull();
  });

  it('LOOK-5: Allow first in one action row, with the harness’s own choices and "Don’t ask again" beside them', () => {
    renderCard();
    const row = screen.getByTestId('approval-actions');
    const names = within(row).getAllByRole('button').map((b) => b.textContent);
    expect(names).toEqual(['Allow once', 'Allow PST for this conversation', 'Edit', 'Deny']);
    expect(within(row).getByText("Don't ask again for this tool")).toBeTruthy();
    for (const button of within(row).getAllByRole('button')) expect(button.classList.contains('touch-size')).toBe(true);
    // What will be sent, the why and the sources read are still there.
    expect(screen.getByTestId('approval-preview')).toBeTruthy();
    expect(screen.getByTestId('approval-why')).toBeTruthy();
    expect(screen.getByTestId('approval-sources')).toBeTruthy();
  });

  it('LOOK-6: "Don’t ask again" only where the server offers the rule', () => {
    renderCard({ approval: jira({ reason: { ...flow, ruleGrant: undefined } }) });
    expect(screen.queryByText("Don't ask again for this tool")).toBeNull();
  });

  it('LOOK-7: the web read and the upload hold name their place in their own words, not "Goes to"', () => {
    renderCard({ approval: jira({ toolName: 'web_search', displayName: undefined, reason: { ...flow, destination: 'example.com' } }) });
    expect(screen.queryByTestId('approval-goes-to')).toBeNull();
  });

  it('LOOK-9: PipesHub’s own schedule and memory cards say no "Goes to": the destination the server names is their title', () => {
    renderCard({
      approval: jira({ toolName: 'schedule_delete', displayName: undefined, args: '{"id":"s1"}', reason: { ...flow, destination: 'Delete a schedule' } }),
    });
    expect(screen.getByTestId('approval-header')).toBeTruthy();
    expect(screen.queryByTestId('approval-goes-to')).toBeNull();
    for (const [toolName, destination] of [
      ['schedule_create', 'Set up a schedule'],
      ['pipeshub@schedules/update', 'Change a schedule'],
      ['pipeshub@memory/forget_memory', 'Forget a memory'],
    ] as const) {
      expect(goesTo({ toolName, reason: { ...flow, destination } }), toolName).toBeUndefined();
    }
    expect(goesTo({ toolName: 'jira__create_issue', reason: flow })).toBe('PST');
  });
});

describe('the legacy look loosens no privacy', () => {
  it('PRIV-1: a viewer the arguments are withheld from sees none, nor Edit; "Goes to" says only what the title said before', () => {
    const { container } = renderCard({ argsHidden: true, authority: { approve: false, deny: true } });
    expect(screen.getByTestId('approval-args-hidden')).toBeTruthy();
    expect(screen.queryByTestId('approval-preview')).toBeNull();
    expect(container.textContent).not.toContain('explore pipeshub as admin');
    expect(screen.queryByTestId('approval-edit')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Allow/ })).toBeNull();
    expect(screen.getByRole('button', { name: /^Deny/ })).toBeTruthy();
  });

  it('PRIV-2: someone who may not decide gets no buttons, no "Needs your approval", and the no-authority line', () => {
    renderCard({ authority: { approve: false, deny: false } });
    expect(screen.queryAllByRole('button')).toEqual([]);
    expect(screen.queryByTestId('approval-needs-you')).toBeNull();
    expect(screen.getByText('Only the person this task runs for, or an approver, can decide.')).toBeTruthy();
  });

  it('PRIV-3: a refused approver keeps the refusal line and the buttons it may still use', () => {
    renderCard({ approval: jira({ errorCode: 'HTTP_AGENT_HARNESS_APPROVER_REQUIRED' }) });
    expect(screen.getByRole('alert').textContent).toBe('Only the person this task runs for, or an approver, can approve it.');
    expect(within(screen.getByTestId('approval-actions')).getAllByRole('button').length).toBeGreaterThan(0);
  });
});
