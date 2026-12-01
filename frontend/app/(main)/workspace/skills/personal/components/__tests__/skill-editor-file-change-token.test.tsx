/**
 * A file change saves a new version of the skill. The editor then saves its text with the new version's token only
 * while nobody else changed the text: a newer text from someone else gets a conflict, never an overwrite.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { SkillFileUploadProps } from '../skill-file-upload';

const mocks = vi.hoisted(() => ({
  api: {
    getSkill: vi.fn(),
    updateSkill: vi.fn(),
    listSkills: vi.fn(),
    getCommandShareTargets: vi.fn(),
    listVersions: vi.fn(),
    rollback: vi.fn(),
  },
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  // The callback the upload was last given: an upload that ends late calls the one it started with.
  lastUploaded: null as null | (() => Promise<void>),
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
// Stands in for an upload that finished: the panel reloads the skill as it does after a real one.
vi.mock('@/config', () => ({
  SkillFileUpload: (props: SkillFileUploadProps) => {
    mocks.lastUploaded = props.onUploaded;
    return <button onClick={() => void props.onUploaded()}>File uploaded</button>;
  },
}));

import { SkillEditorPanel } from '../skill-editor-panel';
import { useSkillsStore } from '../../store';

const LOADED = {
  name: 'deck', description: 'Builds decks', body: 'Use the template.', version: '1.0.0', updatedAt: 100, resources: {},
};
const AFTER_UPLOAD = { ...LOADED, version: '1.0.1', updatedAt: 200, resources: { assets: ['assets/t.pptx'] } };

beforeEach(() => {
  installBrowserShims();
  for (const fn of Object.values(mocks.api)) fn.mockReset();
  mocks.api.listSkills.mockResolvedValue([]);
  mocks.api.getCommandShareTargets.mockResolvedValue(null);
  mocks.api.listVersions.mockResolvedValue([]);
  mocks.api.updateSkill.mockResolvedValue(LOADED);
  mocks.api.getSkill.mockResolvedValueOnce(LOADED);
  renderInTheme(<SkillEditorPanel />);
  act(() => {
    useSkillsStore.setState({ editorOpen: true, editingSkillName: 'deck', editorTab: 'content', editorPrefill: null });
  });
});
afterEach(() => {
  cleanup();
  act(() => {
    useSkillsStore.getState().closeEditor();
    useSkillsStore.setState({ skills: [] });
  });
});

async function uploadAFile(skillAfter: typeof AFTER_UPLOAD) {
  mocks.api.getSkill.mockResolvedValueOnce(skillAfter);
  act(() => useSkillsStore.getState().setEditorTab('resources'));
  fireEvent.click(await screen.findByRole('button', { name: 'File uploaded' }));
  await waitFor(() => expect(mocks.api.getSkill).toHaveBeenCalledTimes(2));
  act(() => useSkillsStore.getState().setEditorTab('content'));
}

async function editAndSave() {
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() => expect(mocks.api.updateSkill).toHaveBeenCalled());
  return mocks.api.updateSkill.mock.calls[0][2];
}

describe('saving after a file change', () => {
  it('saves unsaved edits with the new token when nobody else changed the text', async () => {
    fireEvent.change(await screen.findByDisplayValue('Builds decks'), { target: { value: 'Builds better decks' } });
    await uploadAFile(AFTER_UPLOAD);
    expect(await editAndSave()).toBe(200);
  });

  it('keeps the token it loaded when someone else saved new text meanwhile, so the save gets a conflict', async () => {
    fireEvent.change(await screen.findByDisplayValue('Builds decks'), { target: { value: 'Builds better decks' } });
    await uploadAFile({ ...AFTER_UPLOAD, body: 'Their newer instructions.' });
    expect(await editAndSave()).toBe(100);
  });

  it('keeps what the author typed while the skill was being fetched again', async () => {
    await screen.findByDisplayValue('Builds decks');
    let answer: (skill: typeof AFTER_UPLOAD) => void = () => undefined;
    mocks.api.getSkill.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    act(() => useSkillsStore.getState().setEditorTab('resources'));
    fireEvent.click(await screen.findByRole('button', { name: 'File uploaded' }));
    act(() => useSkillsStore.getState().setEditorTab('content'));
    fireEvent.change(await screen.findByDisplayValue('Builds decks'), { target: { value: 'Typed meanwhile' } });
    await act(async () => answer({ ...AFTER_UPLOAD, description: 'Their newer description' }));
    expect(screen.getByDisplayValue('Typed meanwhile')).toBeTruthy();
    // Their change to the text came in meanwhile, so the save keeps the token it loaded and gets a conflict.
    expect(await editAndSave()).toBe(100);
  });

  it('drops a refresh that comes back after the editor moved to another skill', async () => {
    await screen.findByDisplayValue('Builds decks');
    let answer: (skill: typeof AFTER_UPLOAD) => void = () => undefined;
    mocks.api.getSkill.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    act(() => useSkillsStore.getState().setEditorTab('resources'));
    fireEvent.click(await screen.findByRole('button', { name: 'File uploaded' }));

    mocks.api.getSkill.mockResolvedValueOnce({ ...LOADED, name: 'memo', description: 'Writes memos' });
    act(() => {
      useSkillsStore.setState({ editingSkillName: 'memo', editorTab: 'content' });
    });
    await screen.findByDisplayValue('Writes memos');
    await act(async () => answer({ ...AFTER_UPLOAD, description: 'Builds decks, now with a file' }));
    expect(screen.getByDisplayValue('Writes memos')).toBeTruthy();
    expect(screen.queryByDisplayValue('Builds decks, now with a file')).toBeNull();
  });

  it('drops the refresh of an upload that ends after the editor moved to another skill', async () => {
    await screen.findByDisplayValue('Builds decks');
    act(() => useSkillsStore.getState().setEditorTab('resources'));
    await screen.findByRole('button', { name: 'File uploaded' });
    const startedForDeck = mocks.lastUploaded!; // the upload began while the editor showed deck

    mocks.api.getSkill.mockResolvedValueOnce({ ...LOADED, name: 'memo', description: 'Writes memos' });
    act(() => {
      useSkillsStore.setState({ editingSkillName: 'memo', editorTab: 'content' });
    });
    await screen.findByDisplayValue('Writes memos');
    mocks.api.getSkill.mockResolvedValueOnce({ ...AFTER_UPLOAD, description: 'Builds decks, now with a file' });
    await act(async () => startedForDeck());
    expect(screen.getByDisplayValue('Writes memos')).toBeTruthy();
    expect(screen.queryByDisplayValue('Builds decks, now with a file')).toBeNull();
  });

  it('drops a rollback refresh that comes back after the editor was reopened on the same skill', async () => {
    await screen.findByDisplayValue('Builds decks');
    mocks.api.listVersions.mockResolvedValue([
      { version: '1.0.1', current: true },
      { version: '1.0.0', current: false },
    ]);
    let rolledBack: () => void = () => undefined;
    mocks.api.rollback.mockReturnValueOnce(new Promise<void>((resolve) => { rolledBack = resolve; }));
    act(() => useSkillsStore.getState().setEditorTab('versions'));
    const [rollbackButton] = await screen.findAllByRole('button', { name: /roll back/i });
    fireEvent.click(rollbackButton);
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: /roll back/i }));
    await waitFor(() => expect(mocks.api.rollback).toHaveBeenCalled());

    // Closed and opened again on the same skill while the rollback runs, and edited.
    act(() => useSkillsStore.getState().closeEditor());
    mocks.api.getSkill.mockResolvedValueOnce(LOADED);
    act(() => {
      useSkillsStore.setState({ editorOpen: true, editingSkillName: 'deck', editorTab: 'content', editorPrefill: null });
    });
    fireEvent.change(await screen.findByDisplayValue('Builds decks'), { target: { value: 'Typed after reopening' } });

    mocks.api.getSkill.mockResolvedValueOnce({ ...LOADED, version: '1.0.2', description: 'Rolled back' });
    await act(async () => rolledBack());
    expect(screen.getByDisplayValue('Typed after reopening')).toBeTruthy();
    expect(screen.queryByDisplayValue('Rolled back')).toBeNull();
  });

  it('counts a change to the allowed tools or concepts by someone else as a change to the text', async () => {
    fireEvent.change(await screen.findByDisplayValue('Builds decks'), { target: { value: 'Builds better decks' } });
    await uploadAFile({ ...AFTER_UPLOAD, concepts: ['decks'] } as typeof AFTER_UPLOAD);
    expect(await editAndSave()).toBe(100);
  });

  it('with no unsaved edits, shows the skill as it now is and saves with its token', async () => {
    await screen.findByDisplayValue('Builds decks');
    await uploadAFile({ ...AFTER_UPLOAD, description: 'Their newer description' });
    expect(await screen.findByDisplayValue('Their newer description')).toBeTruthy();
    fireEvent.change(screen.getByDisplayValue('Their newer description'), { target: { value: 'Builds decks' } });
    expect(await editAndSave()).toBe(200);
  });
});
