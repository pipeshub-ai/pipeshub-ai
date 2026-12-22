/** The "+" menu's Actions and MCP servers switches: shown where a chat can use the agent's tools, each off on its own. */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { en } from '@/lib/__tests__/test-i18n';
import { hasNonDefaultSearchCapabilities, PlusMenuButton, PlusMenuContent, type ToolSwitches } from '../plus-menu-button';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

afterEach(() => cleanup());

const switches = (over: Partial<{ actions: boolean; mcpServers: boolean; actionsAvailable: boolean; mcpAvailable: boolean }> = {}) => {
  const onActions = vi.fn();
  const onMcp = vi.fn();
  const tools: ToolSwitches = {
    actions: { on: over.actions ?? true, available: over.actionsAvailable ?? true, onToggle: onActions },
    mcpServers: { on: over.mcpServers ?? true, available: over.mcpAvailable ?? true, onToggle: onMcp },
  };
  return { tools, onActions, onMcp };
};

const menu = (tools?: ToolSwitches) =>
  render(
    <Theme>
      <PlusMenuContent
        onAttachFiles={vi.fn()}
        internalSearch
        webSearch
        onToggleInternalSearch={vi.fn()}
        onToggleWebSearch={vi.fn()}
        tools={tools}
      />
    </Theme>,
  );

const actionsSwitch = () => screen.getByRole('switch', { name: en.chat.agentCapabilities.actions });
const mcpSwitch = () => screen.getByRole('switch', { name: en.chat.agentCapabilities.mcpServers });

describe('the "+" menu Actions and MCP servers switches', () => {
  it('are not shown where the chat cannot use tools', () => {
    menu();
    expect(screen.queryByRole('switch', { name: en.chat.agentCapabilities.actions })).toBeNull();
    expect(screen.queryByRole('switch', { name: en.chat.agentCapabilities.mcpServers })).toBeNull();
  });

  it('show each choice, after the search switches', () => {
    menu(switches({ actions: true, mcpServers: false }).tools);
    expect(actionsSwitch().getAttribute('aria-checked')).toBe('true');
    expect(mcpSwitch().getAttribute('aria-checked')).toBe('false');
    const names = screen.getAllByRole('switch').map((s) => s.getAttribute('aria-label'));
    expect(names).toEqual([
      en.chat.agentCapabilities.internalSearch,
      en.chat.agentCapabilities.webSearch,
      en.chat.agentCapabilities.actions,
      en.chat.agentCapabilities.mcpServers,
    ]);
  });

  it('turn their own group off and on, from the switch or the row', () => {
    const { tools, onActions, onMcp } = switches({ mcpServers: false });
    menu(tools);
    fireEvent.click(actionsSwitch());
    expect(onActions).toHaveBeenCalledWith(false);
    fireEvent.click(screen.getByText(en.chat.agentCapabilities.mcpServers));
    expect(onMcp).toHaveBeenCalledWith(true);
    expect(onActions).toHaveBeenCalledTimes(1);
  });

  it('are disabled, and shown off, where the agent has none attached', () => {
    const { tools, onActions } = switches({ actionsAvailable: false });
    menu(tools);
    expect(actionsSwitch().hasAttribute('disabled')).toBe(true);
    expect(actionsSwitch().getAttribute('aria-checked')).toBe('false');
    fireEvent.click(screen.getByText(en.chat.agentCapabilities.actions));
    expect(onActions).not.toHaveBeenCalled();
    expect(mcpSwitch().hasAttribute('disabled')).toBe(false);
  });
});

describe('the desktop "+" menu', () => {
  const open = (tools?: ToolSwitches) =>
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
          tools={tools}
        />
      </Theme>,
    );

  it('shows both switches where the chat can use tools, and turns one off', () => {
    const { tools, onMcp } = switches();
    open(tools);
    expect(screen.getAllByLabelText(en.chat.agentCapabilities.actions).length).toBeGreaterThan(0);
    const mcp = screen.getAllByLabelText(en.chat.agentCapabilities.mcpServers);
    fireEvent.click(mcp[mcp.length - 1]!);
    expect(onMcp).toHaveBeenCalledWith(false);
  });

  it('marks the + button as filtered while a group is off', () => {
    open(switches({ actions: false }).tools);
    // An open modal menu hides its trigger from the accessibility tree.
    expect(screen.getByRole('button', { name: en.chat.plusMenu.ariaLabelFiltersApplied, hidden: true })).toBeTruthy();
  });

  it('leaves both switches out where the chat cannot use tools', () => {
    open();
    expect(screen.queryAllByLabelText(en.chat.agentCapabilities.actions)).toHaveLength(0);
  });
});

describe('the "+" button marks a group switched off as a filter', () => {
  it('counts Actions or MCP servers off, and nothing when both are on or not given', () => {
    expect(hasNonDefaultSearchCapabilities(true, true)).toBe(false);
    expect(hasNonDefaultSearchCapabilities(true, true, { actions: true, mcpServers: true })).toBe(false);
    expect(hasNonDefaultSearchCapabilities(true, true, { actions: false, mcpServers: true })).toBe(true);
    expect(hasNonDefaultSearchCapabilities(true, true, { actions: true, mcpServers: false })).toBe(true);
  });
});
