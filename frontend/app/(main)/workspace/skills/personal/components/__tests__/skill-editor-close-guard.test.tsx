/**
 * The skill editor asks before it drops unsaved edits, checks a new skill's name as the server does, and keeps focus
 * inside the drawer while it is open.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { SkillFileUploadProps } from '../skill-file-upload';
import type { SkillMetadata } from '../../types';

const mocks = vi.hoisted(() => ({
  api: {
    createSkill: vi.fn(),
    createSkillWithFiles: vi.fn(),
    getSkill: vi.fn(),
    listSkills: vi.fn(),
    getCommandShareTargets: vi.fn(),
    listVersions: vi.fn(),
  },
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: mocks.toast }));
vi.mock('@/chat/commands', () => ({ useCommandCatalog: { getState: () => ({ invalidate: vi.fn() }) } }));
vi.mock('../markdown-editor', () => ({ MarkdownEditor: () => null }));
vi.mock('../skill-command-tab', () => ({ SkillCommandTab: () => null, commandProblem: () => null }));
vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return { ...actual, SkillsApi: mocks.api };
});
vi.mock('@/config', () => ({
  SkillFileUpload: (props: SkillFileUploadProps) =>
    props.onStage ? <button onClick={() => props.onStage!([new File(['x'], 'a.pptx')])}>Stage picked files</button> : null,
}));

import { SkillEditorPanel } from '../skill-editor-panel';
import { useSkillsStore } from '../../store';

const SKILL = { name: 'deck', description: 'Builds decks', body: 'Use the template.', version: '1.0.0', resources: {} };
const PREFILL = { prefillName: 'deck', prefillDescription: 'Builds decks', prefillBody: 'Use the template.' };

function openCreate(prefill: typeof PREFILL | null = null, skills: Partial<SkillMetadata>[] = []) {
  act(() => {
    useSkillsStore.setState({
      skills: skills as SkillMetadata[],
      editorOpen: true,
      editingSkillName: null,
      editorTab: 'content',
      editorPrefill: prefill,
    });
  });
}

function openEdit() {
  act(() => {
    useSkillsStore.setState({ editorOpen: true, editingSkillName: 'deck', editorTab: 'content', editorPrefill: null });
  });
}

const isOpen = () => useSkillsStore.getState().editorOpen;
const nameField = () => screen.getByPlaceholderText('e.g. pdf-table-extractor') as HTMLInputElement;
const createButton = () => screen.getByRole('button', { name: 'Create' });

beforeEach(() => {
  installBrowserShims();
  for (const fn of Object.values(mocks.api)) fn.mockReset();
  mocks.api.listSkills.mockResolvedValue([]);
  mocks.api.getCommandShareTargets.mockResolvedValue(null);
  mocks.api.listVersions.mockResolvedValue([]);
  mocks.api.getSkill.mockResolvedValue(SKILL);
  renderInTheme(<SkillEditorPanel />);
});
afterEach(() => {
  cleanup();
  act(() => {
    useSkillsStore.getState().closeEditor();
    useSkillsStore.setState({ skills: [] });
  });
});

describe('closing the skill editor', () => {
  it('closes at once when nothing was changed', () => {
    openCreate();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(isOpen()).toBe(false);
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('asks before it drops a new skill that was typed, and keeps it on Keep editing', async () => {
    openCreate();
    fireEvent.change(nameField(), { target: { value: 'draft' } });
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));

    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('Discard your changes?');
    expect(isOpen()).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Keep editing' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(isOpen()).toBe(true);
    expect(nameField().value).toBe('draft');

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Discard' }));
    await waitFor(() => expect(isOpen()).toBe(false));
  });

  it('counts a staged file as a change', async () => {
    openCreate();
    act(() => useSkillsStore.getState().setEditorTab('resources'));
    fireEvent.click(screen.getByRole('button', { name: 'Stage picked files' }));
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(await screen.findByRole('alertdialog')).toBeTruthy();
    expect(isOpen()).toBe(true);
  });

  it('edit mode: closes at once when the loaded skill is unchanged, and asks once it was edited', async () => {
    openEdit();
    await screen.findByDisplayValue('Builds decks');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(isOpen()).toBe(false);

    openEdit();
    fireEvent.change(await screen.findByDisplayValue('Builds decks'), { target: { value: 'Builds better decks' } });
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(await screen.findByRole('alertdialog')).toBeTruthy();
    expect(isOpen()).toBe(true);
  });
});

describe('the name of a new skill', () => {
  it.each([
    ['Deck!', 'Name must be lowercase letters, numbers, and single hyphens.'],
    ['a'.repeat(65), 'A name can be at most 64 characters long.'],
  ])('refuses %s under the field and keeps Create off', (name, message) => {
    openCreate(PREFILL);
    expect(createButton().hasAttribute('disabled')).toBe(false);
    fireEvent.change(nameField(), { target: { value: name } });
    expect(screen.getByText(message)).toBeTruthy();
    expect(createButton().hasAttribute('disabled')).toBe(true);
  });

  it("refuses a built-in skill's name, and one already taken", () => {
    openCreate(PREFILL, [
      { name: 'pptx', source: 'builtin' },
      { name: 'mine', source: 'manual' },
    ]);
    fireEvent.change(nameField(), { target: { value: 'pptx' } });
    expect(screen.getByText('pptx is the name of a built-in skill. Choose another name.')).toBeTruthy();
    expect(createButton().hasAttribute('disabled')).toBe(true);

    fireEvent.change(nameField(), { target: { value: 'mine' } });
    expect(screen.getByText("There's already a skill named mine. Choose another name.")).toBeTruthy();
    expect(createButton().hasAttribute('disabled')).toBe(true);

    fireEvent.change(nameField(), { target: { value: 'pptx-notes' } });
    expect(createButton().hasAttribute('disabled')).toBe(false);
  });
});

describe('focus in the skill editor', () => {
  it('starts on Name, keeps Tab inside the drawer, and goes back to the opener on close', async () => {
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    opener.focus();
    openCreate(PREFILL);

    await waitFor(() => expect(document.activeElement).toBe(nameField()));

    const close = screen.getByRole('button', { name: 'Close' });
    createButton().focus();
    fireEvent.keyDown(createButton(), { key: 'Tab' });
    expect(document.activeElement).toBe(close);
    fireEvent.keyDown(close, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(createButton());

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(isOpen()).toBe(false);
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });
});
