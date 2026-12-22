/** The "+" menu's Actions switch: one switch for the agent's toolsets and MCP servers, shown where a chat can use them. */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { en } from '@/lib/__tests__/test-i18n';
import { hasNonDefaultSearchCapabilities, PlusMenuButton, PlusMenuContent, PlusMenuSheet, type ToolSwitch } from '../plus-menu-button';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

afterEach(() => cleanup());

const actionsSwitchProps = (over: Partial<{ on: boolean; available: boolean }> = {}) => {
  const onToggle = vi.fn();
  const actions: ToolSwitch = { on: over.on ?? true, available: over.available ?? true, onToggle };
  return { actions, onToggle };
};

const menu = (actions?: ToolSwitch) =>
  render(
    <Theme>
      <PlusMenuContent
        onAttachFiles={vi.fn()}
        internalSearch
        webSearch
        onToggleInternalSearch={vi.fn()}
        onToggleWebSearch={vi.fn()}
        actions={actions}
      />
    </Theme>,
  );

const actionsSwitch = () => screen.getByRole('switch', { name: en.chat.agentCapabilities.actions });

describe('the "+" menu Actions switch', () => {
  it('is not shown where the chat cannot use tools', () => {
    menu();
    expect(screen.queryByRole('switch', { name: en.chat.agentCapabilities.actions })).toBeNull();
  });

  it('is one switch, after the search switches, with no separate MCP servers switch', () => {
    menu(actionsSwitchProps({ on: false }).actions);
    expect(actionsSwitch().getAttribute('aria-checked')).toBe('false');
    const names = screen.getAllByRole('switch').map((s) => s.getAttribute('aria-label'));
    expect(names).toEqual([
      en.chat.agentCapabilities.internalSearch,
      en.chat.agentCapabilities.webSearch,
      en.chat.agentCapabilities.actions,
    ]);
  });

  it('turns off and on, from the switch or the row', () => {
    const { actions, onToggle } = actionsSwitchProps();
    menu(actions);
    fireEvent.click(actionsSwitch());
    expect(onToggle).toHaveBeenCalledWith(false);
    cleanup();
    const off = actionsSwitchProps({ on: false });
    menu(off.actions);
    fireEvent.click(screen.getByText(en.chat.agentCapabilities.actions));
    expect(off.onToggle).toHaveBeenCalledWith(true);
  });

  it('is disabled, and shown off, where the agent has no toolsets or MCP servers', () => {
    const { actions, onToggle } = actionsSwitchProps({ available: false });
    menu(actions);
    expect(actionsSwitch().hasAttribute('disabled')).toBe(true);
    expect(actionsSwitch().getAttribute('aria-checked')).toBe('false');
    fireEvent.click(screen.getByText(en.chat.agentCapabilities.actions));
    expect(onToggle).not.toHaveBeenCalled();
  });

  it('says in its tooltip that it covers MCP servers too', () => {
    expect(en.chat.agentCapabilities.actionsTooltip).toMatch(/MCP servers/);
    expect((en.chat.agentCapabilities as Record<string, string>).mcpServers).toBeUndefined();
  });
});

describe('the desktop "+" menu', () => {
  const open = (actions?: ToolSwitch) =>
    render(
      <Theme>
        <PlusMenuButton
          open
          onOpenChange={vi.fn()}
          onAttachFiles={vi.fn()}
          activeIconColor="var(--gray-11)"
          internalSearch
          webSearch
          onToggleInternalSearch={vi.fn()}
          onToggleWebSearch={vi.fn()}
          actions={actions}
        />
      </Theme>,
    );

  it('shows the Actions switch where the chat can use tools, and turns it off', () => {
    const { actions, onToggle } = actionsSwitchProps();
    open(actions);
    const rows = screen.getAllByLabelText(en.chat.agentCapabilities.actions);
    fireEvent.click(rows[rows.length - 1]!);
    expect(onToggle).toHaveBeenCalledWith(false);
  });

  it('marks the + button as filtered while Actions is off', () => {
    open(actionsSwitchProps({ on: false }).actions);
    // An open modal menu hides its trigger from the accessibility tree.
    expect(screen.getByRole('button', { name: en.chat.plusMenu.ariaLabelFiltersApplied, hidden: true })).toBeTruthy();
  });

  it('does not mark the + button where the agent has nothing to switch off', () => {
    open(actionsSwitchProps({ on: false, available: false }).actions);
    expect(screen.queryByRole('button', { name: en.chat.plusMenu.ariaLabelFiltersApplied, hidden: true })).toBeNull();
  });

  it('leaves the switch out where the chat cannot use tools', () => {
    open();
    expect(screen.queryAllByLabelText(en.chat.agentCapabilities.actions)).toHaveLength(0);
  });
});

describe('the mobile "+" sheet', () => {
  const rowOf = (label: string) => screen.getByText(label).closest('[style*="height"]') as HTMLElement | null;

  it('gives every switch row a 44px touch target, while the desktop rows stay 32px', () => {
    render(
      <Theme>
        <PlusMenuSheet
          open
          onOpenChange={vi.fn()}
          onAttachFiles={vi.fn()}
          internalSearch
          webSearch
          onToggleInternalSearch={vi.fn()}
          onToggleWebSearch={vi.fn()}
          actions={actionsSwitchProps().actions}
        />
      </Theme>,
    );
    for (const label of [en.chat.agentCapabilities.actions, en.chat.agentCapabilities.internalSearch]) {
      expect(rowOf(label)?.style.minHeight).toBe('44px');
    }
    cleanup();
    menu(actionsSwitchProps().actions);
    expect(rowOf(en.chat.agentCapabilities.actions)?.style.height).toBe('32px');
  });
});

describe('the "+" button marks Actions switched off as a filter', () => {
  it('counts Actions off, and nothing when it is on or not given', () => {
    expect(hasNonDefaultSearchCapabilities(true, true)).toBe(false);
    expect(hasNonDefaultSearchCapabilities(true, true, true)).toBe(false);
    expect(hasNonDefaultSearchCapabilities(true, true, false)).toBe(true);
  });
});
