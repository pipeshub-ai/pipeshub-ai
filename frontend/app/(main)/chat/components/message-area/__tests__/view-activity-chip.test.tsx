/**
 * "View activity" on an answer's steps header: a small chip in the app's accent green (it read as grey on grey), kept
 * on the summary's row. A long summary gives way with an ellipsis; the chip never drops to a line of its own.
 */
import React from 'react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import type { MessagePart } from '../../../types';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));

const { CollapsibleActivitySection } = await import('../agent-activity');
const { ViewActivityButton } = await import('../../activity-panel/activity-panel-host');

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(cleanup);

const RUN = { sessionId: 'ses-1', runId: 'run-1' };
// The answer in the report: five Jira steps and an approval, a summary far wider than its row.
const jiraStep = (id: string, name: string) =>
  ({ type: 'tool_call', toolCallId: id, toolName: `jira__${name}`, status: 'completed' }) as unknown as MessagePart;
const parts = [
  jiraStep('c1', 'get_projects'),
  jiraStep('c2', 'get_project_metadata'),
  jiraStep('c3', 'get_create_issue_fields'),
  jiraStep('c4', 'search_issues'),
  jiraStep('c5', 'create_issue'),
];

function renderHeader() {
  return render(
    <Theme accentColor="jade">
      <div style={{ width: 600 }}>
        <CollapsibleActivitySection parts={parts} trailing={<ViewActivityButton run={RUN as never} isMobile={false} />}>
          <div>steps</div>
        </CollapsibleActivitySection>
      </div>
    </Theme>,
  );
}

describe('View activity on the steps header', () => {
  it('VA-1: is a small chip in the accent green, never grey', () => {
    renderHeader();
    const chip = screen.getByRole('button', { name: /View activity/ });
    // Radix colours a button by its own colour, else (an empty data-accent-color) by the theme's accent.
    expect(chip.getAttribute('data-accent-color') ?? '').toBe('');
    expect(chip.className).toContain('rt-r-size-1');
    expect(chip.className).toMatch(/rt-variant-(ghost|soft)/);
    expect(chip.className).toContain('view-activity-chip');
    // The icon follows the chip's text colour; nothing in it is grey.
    expect(chip.innerHTML.toLowerCase()).toContain('color: currentcolor');
    expect(chip.innerHTML).not.toContain('var(--gray-11)');
  });

  it('VA-3: its colours are the accent, one step darker on the hover and open tints (AA in the light theme)', () => {
    const css = readFileSync(resolve(process.cwd(), 'app/globals.css'), 'utf8').replace(/\s+/g, ' ');
    expect(css).toContain('.rt-BaseButton.view-activity-chip { color: var(--accent-11); }');
    expect(css).toMatch(/\.rt-BaseButton\.view-activity-chip:where\(:hover, \[aria-expanded='true'\]\) \{ color: var\(--accent-12\); \}/);
  });

  it('VA-2: sits on the summary\'s row, which never wraps; the summary truncates and keeps its words in a tooltip', () => {
    renderHeader();
    const row = screen.getByTestId('activity-summary-row');
    expect(row.className).toContain('rt-r-fw-nowrap');
    const summary = screen.getByTestId('activity-summary');
    const chip = screen.getByRole('button', { name: /View activity/ });
    // Both on the one row: the summary and the chip's own holder are children of it.
    expect(summary.parentElement).toBe(row);
    const holder = screen.getByTestId('activity-summary-trailing');
    expect(holder.parentElement).toBe(row);
    expect(holder.contains(chip)).toBe(true);
    // The chip's holder never shrinks; the summary does, to an ellipsis.
    expect(holder.className).toContain('rt-r-fs-0');
    expect(summary.style.minWidth).toMatch(/^0(px)?$/);
    const text = screen.getByTestId('activity-summary-text');
    expect(text.className).toContain('rt-truncate');
    expect(text.getAttribute('title')).toBe(text.textContent);
    expect(text.textContent).toContain('Jira');
  });

  it('VA-4: a long waiting line gives way with an ellipsis, its words in a tooltip, and View activity keeps its place', () => {
    const line = 'Waiting for you to reconnect GitHub so the agent can open the pull request it prepared';
    render(
      <Theme accentColor="jade">
        <CollapsibleActivitySection
          parts={parts}
          waiting={1}
          waitingLine={line}
          trailing={<ViewActivityButton run={RUN as never} isMobile={false} />}
        >
          <div>steps</div>
        </CollapsibleActivitySection>
      </Theme>,
    );
    const badge = screen.getByTestId('interaction-waiting-count');
    expect(badge.className).toContain('rt-truncate');
    expect(badge.getAttribute('title')).toBe(line);
    expect(badge.textContent).toBe(line);
    expect(badge.style.minWidth).toMatch(/^0(px)?$/);
    expect(badge.style.flexShrink).toBe('1');
    const row = screen.getByTestId('activity-summary-row');
    expect(badge.parentElement).toBe(row);
    expect(screen.getByTestId('activity-summary-trailing').className).toContain('rt-r-fs-0');
  });
});
