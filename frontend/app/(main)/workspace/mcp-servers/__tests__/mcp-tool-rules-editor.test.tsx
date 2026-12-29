import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { McpRuleTool } from '../tool-rules';
import type { McpToolRuleCaps } from '../tool-rule-caps';
import type { McpToolRule } from '../types';
import { refusal } from '../../__tests__/refusal';

const api = vi.hoisted(() => ({
  getMyToolRules: vi.fn(),
  updateMyToolRules: vi.fn(),
}));
const toasts = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock('../api', () => ({ McpServersApi: api }));
vi.mock('@/lib/store/toast-store', () => ({ toast: toasts }));

import { McpToolRulesList, useToolRulesEditor } from '../components/mcp-tool-rules-editor';

const TOOLS: McpRuleTool[] = [
  { name: 'search', title: 'Search issues', kind: 'read', kindSource: 'server' },
  { name: 'create_issue', kind: 'write', kindSource: 'none' },
  { name: 'delete_issue', kind: 'destructive', kindSource: 'name' },
];

/** The rules as the server page shows them: the list, and a save that reports whether it worked. */
function RulesHarness({ tools, onSaved }: { tools: McpRuleTool[]; onSaved: () => void }) {
  const editor = useToolRulesEditor('inst-1', tools);
  return (
    <>
      <McpToolRulesList editor={editor} />
      <button
        type="button"
        disabled={editor.loading || Boolean(editor.loadError) || editor.changes === 0}
        onClick={() => void editor.save().then((ok) => ok && onSaved())}
      >
        Save
      </button>
    </>
  );
}

function open(tools: McpRuleTool[] = TOOLS) {
  const onSaved = vi.fn();
  renderInTheme(<RulesHarness tools={tools} onSaved={onSaved} />);
  return onSaved;
}

function ruleRow(name: string) {
  return within(screen.getByRole('radiogroup', { name }));
}

/** The segment that is on (Radix draws each label twice, so it's found by its accessible name). */
function chosen(name: string): string | undefined {
  return ['Pre-approved', 'Allow on approval', 'Deny'].find((label) =>
    ruleRow(name).queryByRole('radio', { name: label, checked: true })
  );
}

beforeEach(() => {
  installBrowserShims();
  api.getMyToolRules.mockResolvedValue({ tools: {} });
  api.updateMyToolRules.mockResolvedValue({ tools: {} });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the tool rules editor', () => {
  it('shows each tool where it starts, or the rule saved for it', async () => {
    api.getMyToolRules.mockResolvedValue({ tools: { search: 'block' } });
    open();

    await screen.findByRole('radiogroup', { name: 'search' });
    expect(api.getMyToolRules).toHaveBeenCalledWith('inst-1');
    expect(chosen('search')).toBe('Deny');
    expect(chosen('create_issue')).toBe('Allow on approval');
    expect(chosen('delete_issue')).toBe('Deny');
  });

  it('groups the tools by what they do to data, deleting ones first', async () => {
    open();

    await screen.findByRole('radiogroup', { name: 'search' });
    const groups = screen.getAllByTestId(/^tool-group-/).map((group) => group.dataset.testid);
    expect(groups).toEqual(['tool-group-destructive', 'tool-group-write', 'tool-group-read']);
    expect(within(screen.getByTestId('tool-group-destructive')).getByText('Review these first')).toBeTruthy();
  });

  it('saves only what differs from the starting rules', async () => {
    const onSaved = open();

    await screen.findByRole('radiogroup', { name: 'create_issue' });
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(ruleRow('create_issue').getByRole('radio', { name: 'Pre-approved' }));
    fireEvent.click(ruleRow('delete_issue').getByRole('radio', { name: 'Allow on approval' }));
    fireEvent.click(ruleRow('search').getByRole('radio', { name: 'Pre-approved' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(api.updateMyToolRules).toHaveBeenCalledWith('inst-1', { tools: { create_issue: 'allow', delete_issue: 'ask' } });
    expect(toasts.success).toHaveBeenCalledWith('Tool approvals saved');
  });

  it('reports a failed save and keeps the changes', async () => {
    api.updateMyToolRules.mockRejectedValue(new Error('boom'));
    const onSaved = open();

    fireEvent.click(ruleRow((await screen.findByRole('radiogroup', { name: 'search' })).getAttribute('aria-label')!).getByRole('radio', { name: 'Deny' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(toasts.error).toHaveBeenCalled());
    expect(onSaved).not.toHaveBeenCalled();
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("keeps the save's title over the server's reason and reference", async () => {
    api.updateMyToolRules.mockRejectedValue(refusal(409, 'Someone else changed these approvals. Reload and try again.'));
    open();

    fireEvent.click(ruleRow((await screen.findByRole('radiogroup', { name: 'search' })).getAttribute('aria-label')!).getByRole('radio', { name: 'Deny' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(toasts.error).toHaveBeenCalled());
    expect(toasts.error).toHaveBeenCalledWith("Couldn't save the tool approvals", {
      description: 'Someone else changed these approvals. Reload and try again. Reference: req-e9e',
      showCloseButton: true,
    });
  });

  it('never shows technical text when the rules cannot be loaded', async () => {
    api.getMyToolRules.mockRejectedValue(refusal(500, 'Traceback (most recent call last): KeyError'));
    open();
    expect((await screen.findByRole('alert')).querySelector('.rt-CalloutText')?.textContent).toBe("Couldn't load the rules.");
  });

  it('says so when the rules cannot be loaded, and offers no save', async () => {
    api.getMyToolRules.mockRejectedValue(new Error('down'));
    open();

    expect((await screen.findByRole('alert')).querySelector('.rt-CalloutText')?.textContent).toBe("Couldn't load the rules.");
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('offers search only for a long list, and clears it', async () => {
    const many = Array.from({ length: 12 }, (_, i) => ({ name: `tool_${i}`, kind: 'write' as const }));
    open(many);

    fireEvent.change(await screen.findByPlaceholderText('Search by name or ID'), { target: { value: 'zzz' } });
    expect(screen.getByText('No tools match your search.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear search' }));
    expect(screen.getByRole('radiogroup', { name: 'tool_11' })).toBeTruthy();
  });

  it('has no search for a short list', async () => {
    open();
    await screen.findByRole('radiogroup', { name: 'search' });
    expect(screen.queryByPlaceholderText('Search by name or ID')).toBeNull();
  });

  it('keeps a rule for a tool the server no longer lists', async () => {
    api.getMyToolRules.mockResolvedValue({ tools: { archive_issue: 'block' } });
    open([]);

    expect(await screen.findByRole('radiogroup', { name: 'archive_issue' })).toBeTruthy();
    expect(screen.getByTestId('tool-group-notOffered')).toBeTruthy();
  });
});

describe('the tool rules editor under rules a person can only tighten', () => {
  const describeCap = (rule: McpToolRule) => `Set for everyone: ${rule}`;

  function caps(rules: Record<string, McpToolRule>, more: Partial<McpToolRuleCaps> = {}): McpToolRuleCaps {
    return { loading: false, error: null, rules, describe: describeCap, ...more };
  }

  function CappedHarness({ capped, onSaved }: { capped: McpToolRuleCaps; onSaved: () => void }) {
    const editor = useToolRulesEditor('inst-1', TOOLS, true, { caps: capped });
    return (
      <>
        <McpToolRulesList editor={editor} />
        <button type="button" onClick={() => void editor.save().then((ok) => ok && onSaved())}>
          Save
        </button>
      </>
    );
  }

  function openCapped(capped: McpToolRuleCaps) {
    const onSaved = vi.fn();
    renderInTheme(<CappedHarness capped={capped} onSaved={onSaved} />);
    return onSaved;
  }

  function disabled(name: string, label: string): boolean {
    return ruleRow(name).getByRole('radio', { name: label }).getAttribute('aria-disabled') === 'true';
  }

  it('shows the stricter rule, says why, and turns off the looser choices', async () => {
    api.getMyToolRules.mockResolvedValue({ tools: { search: 'allow' } });
    const onSaved = openCapped(caps({ create_issue: 'block', search: 'ask' }, { note: 'Some rules are set for everyone.' }));

    await screen.findByRole('radiogroup', { name: 'create_issue' });
    expect(chosen('create_issue')).toBe('Deny');
    expect(chosen('search')).toBe('Allow on approval');
    expect(disabled('create_issue', 'Pre-approved')).toBe(true);
    expect(disabled('create_issue', 'Allow on approval')).toBe(true);
    expect(disabled('create_issue', 'Deny')).toBe(false);
    expect(disabled('search', 'Pre-approved')).toBe(true);
    expect(disabled('search', 'Deny')).toBe(false);
    expect(screen.getByText('Set for everyone: block')).toBeTruthy();
    expect(screen.getByText('Some rules are set for everyone.')).toBeTruthy();
    // The caption is what a screen reader reads for the row's choices.
    const describedBy = screen.getByRole('radiogroup', { name: 'create_issue' }).getAttribute('aria-describedby');
    expect(document.getElementById(describedBy ?? '')?.textContent).toBe('Set for everyone: block');
    // A tool without a cap is as before.
    expect(disabled('delete_issue', 'Pre-approved')).toBe(false);
    expect(screen.getByRole('radiogroup', { name: 'delete_issue' }).hasAttribute('aria-describedby')).toBe(false);

    // A looser choice is not taken.
    fireEvent.click(ruleRow('create_issue').getByRole('radio', { name: 'Pre-approved' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(api.updateMyToolRules).toHaveBeenCalledWith('inst-1', expect.objectContaining({ tools: { search: 'allow' } }));
  });

  it('shows an Allow set for everyone with every choice still open', async () => {
    openCapped(caps({ delete_issue: 'allow' }));

    await screen.findByRole('radiogroup', { name: 'delete_issue' });
    expect(chosen('delete_issue')).toBe('Pre-approved');
    expect(screen.getByText('Set for everyone: allow')).toBeTruthy();
    for (const label of ['Pre-approved', 'Allow on approval', 'Deny']) expect(disabled('delete_issue', label)).toBe(false);
  });

  it("lists a capped tool the server doesn't offer now", async () => {
    openCapped(caps({ archive_issue: 'ask' }));
    expect(await screen.findByRole('radiogroup', { name: 'archive_issue' })).toBeTruthy();
  });

  it('keeps a stricter rule the person set under an Allow, though it equals where the tool starts', async () => {
    api.getMyToolRules.mockResolvedValue({ tools: { create_issue: 'ask' } });
    const onSaved = openCapped(caps({ create_issue: 'allow' }));

    await screen.findByRole('radiogroup', { name: 'create_issue' });
    expect(chosen('create_issue')).toBe('Allow on approval');
    fireEvent.click(ruleRow('search').getByRole('radio', { name: 'Deny' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(api.updateMyToolRules).toHaveBeenCalledWith('inst-1', expect.objectContaining({ tools: { create_issue: 'ask', search: 'block' } }));
  });

  it("keeps the person's own Deny where the cap is a Deny too, though it equals where the tool starts", async () => {
    api.getMyToolRules.mockResolvedValue({ tools: { delete_issue: 'block' } });
    const onSaved = openCapped(caps({ delete_issue: 'block' }));

    await screen.findByRole('radiogroup', { name: 'delete_issue' });
    fireEvent.click(ruleRow('search').getByRole('radio', { name: 'Deny' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(api.updateMyToolRules).toHaveBeenCalledWith('inst-1', expect.objectContaining({ tools: { delete_issue: 'block', search: 'block' } }));
  });

  it('refuses to save while the caps load or after they failed, and saves once they are known', async () => {
    api.getMyToolRules.mockResolvedValue({ tools: { create_issue: 'ask' } });
    const onSaved = vi.fn();
    const loading = caps({}, { loading: true });
    const failed = caps({}, { error: "Couldn't load the rules set for everyone." });
    const known = caps({ create_issue: 'allow' });
    const view = renderInTheme(<CappedHarness capped={loading} onSaved={onSaved} />);
    await waitFor(() => expect(api.getMyToolRules).toHaveBeenCalled());

    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    // The person is told why nothing was saved.
    await waitFor(() =>
      expect(toasts.error).toHaveBeenLastCalledWith("Couldn't save the tool approvals", {
        description: 'The rules for these tools are still loading. Try again in a moment.',
      })
    );
    view.rerender(
      <Theme>
        <CappedHarness capped={failed} onSaved={onSaved} />
      </Theme>
    );
    await screen.findByRole('alert');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(toasts.error).toHaveBeenLastCalledWith("Couldn't save the tool approvals", {
        description: "Couldn't load the rules set for everyone.",
      })
    );
    expect(api.updateMyToolRules).not.toHaveBeenCalled();

    view.rerender(
      <Theme>
        <CappedHarness capped={known} onSaved={onSaved} />
      </Theme>
    );
    await screen.findByRole('radiogroup', { name: 'create_issue' });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    // The person's Ask under the Allow survives, which a save made without the caps would have dropped.
    expect(api.updateMyToolRules).toHaveBeenCalledTimes(1);
    expect(api.updateMyToolRules).toHaveBeenCalledWith('inst-1', expect.objectContaining({ tools: { create_issue: 'ask' } }));
  });

  it('shows no rules to edit while the caps load, or when they fail', async () => {
    openCapped(caps({}, { loading: true }));
    expect(await screen.findByText('Loading…')).toBeTruthy();
    expect(screen.queryByRole('radiogroup')).toBeNull();
    cleanup();

    openCapped(caps({}, { error: "Couldn't load the rules set for everyone." }));
    expect((await screen.findByRole('alert')).textContent).toContain("Couldn't load the rules set for everyone.");
    expect(screen.queryByRole('radiogroup')).toBeNull();
  });
});
