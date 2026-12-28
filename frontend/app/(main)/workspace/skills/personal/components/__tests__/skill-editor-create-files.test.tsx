/**
 * The "New skill" form takes files: they are staged in the Resources tab, sent with Create in one request, a refused
 * one is marked where it is listed, and the panel closes once the skill is created.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { apiFailure, installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { SkillFileUploadProps } from '../skill-file-upload';

const MiB = 1024 * 1024;

const mocks = vi.hoisted(() => ({
  api: {
    createSkill: vi.fn(),
    createSkillWithFiles: vi.fn(),
    getSkill: vi.fn(),
    listSkills: vi.fn(),
    listVersions: vi.fn(),
    approveCandidate: vi.fn(),
  },
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  upload: { files: [] as File[], props: null as SkillFileUploadProps | null },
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
// The upload control of another build: here, a button that hands the test's files to `onStage`.
vi.mock('@/config', () => ({
  SkillFileUpload: (props: SkillFileUploadProps) => {
    mocks.upload.props = props;
    return props.onStage ? <button onClick={() => props.onStage!(mocks.upload.files)}>Stage picked files</button> : null;
  },
}));

import { SkillEditorPanel } from '../skill-editor-panel';
import { useSkillsStore } from '../../store';

const SKILL = {
  name: 'deck',
  description: 'Builds decks',
  body: 'Use the template.',
  version: '1.0.0',
  resources: { files: ['notes.md'] },
};

function file(name: string, bytes = 3): File {
  const f = new File([new Uint8Array(Math.min(bytes, 8))], name);
  if (bytes > 8) Object.defineProperty(f, 'size', { value: bytes });
  return f;
}

function openCreate(tab: 'content' | 'resources' = 'resources') {
  act(() => {
    useSkillsStore.setState({
      editorOpen: true,
      editingSkillName: null,
      editorTab: tab,
      editorPrefill: { prefillName: 'deck', prefillDescription: 'Builds decks', prefillBody: 'Use the template.' },
    });
  });
  renderInTheme(<SkillEditorPanel />);
}

function addText(path: string, content = 'hello') {
  fireEvent.change(screen.getByPlaceholderText('references/notes.md'), { target: { value: path } });
  const textareas = screen.getAllByRole('textbox');
  fireEvent.change(textareas[textareas.length - 1], { target: { value: content } });
  fireEvent.click(screen.getByRole('button', { name: 'Add text file' }));
}

const stagePicked = (...files: File[]) => {
  mocks.upload.files = files;
  fireEvent.click(screen.getByRole('button', { name: 'Stage picked files' }));
};

const createButton = () => screen.getByRole('button', { name: /Create|Uploading|Creating/ });

beforeEach(() => {
  installBrowserShims();
  for (const fn of Object.values(mocks.api)) fn.mockReset();
  for (const fn of Object.values(mocks.toast)) fn.mockReset();
  mocks.api.listSkills.mockResolvedValue([]);
  mocks.api.listVersions.mockResolvedValue([]);
  mocks.api.getSkill.mockResolvedValue(SKILL);
  mocks.api.createSkill.mockResolvedValue({ name: 'deck' });
  mocks.api.createSkillWithFiles.mockResolvedValue({ name: 'deck' });
  mocks.upload.files = [];
  mocks.upload.props = null;
});
afterEach(() => {
  cleanup();
  act(() => useSkillsStore.getState().closeEditor());
});

describe('the New skill form', () => {
  it('opens its Resources tab and has no Versions tab', () => {
    openCreate('content');
    const resources = screen.getByRole('tab', { name: 'Resources' });
    expect(resources.hasAttribute('disabled')).toBe(false);
    expect(resources.getAttribute('data-disabled')).toBeNull();
    expect(screen.queryByRole('tab', { name: 'Versions' })).toBeNull();
  });

  it('stages a text file without writing it, counts it on the tab, and removes it', () => {
    openCreate();
    addText('references/notes.md', 'héllo');
    const list = screen.getByRole('list');
    expect(within(list).getByText('references/notes.md')).toBeTruthy();
    expect(within(list).getByText('6 B')).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'Resources (1)' })).toBeTruthy();
    expect(mocks.api.createSkill).not.toHaveBeenCalled();
    expect(mocks.api.createSkillWithFiles).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Remove references/notes.md' }));
    expect(screen.queryByRole('list')).toBeNull();
    expect(screen.getByRole('tab', { name: 'Resources' })).toBeTruthy();
  });

  it('hands the upload control a stage callback and the staged paths', () => {
    openCreate();
    addText('notes.md');
    stagePicked(file('template.pptx'))
    expect(mocks.upload.props?.existingPaths).toEqual(['notes.md', 'assets/template.pptx']);
    expect(screen.getByRole('tab', { name: 'Resources (2)' })).toBeTruthy();
  });

  it('asks before a file replaces a staged one, and replaces it only when confirmed', async () => {
    openCreate();
    stagePicked(file('template.pptx', 3));
    stagePicked(file('template.pptx', 5));
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('template.pptx');
    // The open dialog hides the rest of the drawer from the accessibility tree.
    expect(within(screen.getByRole('list', { hidden: true })).getByText('3 B')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Replace' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(within(screen.getByRole('list')).getByText('5 B')).toBeTruthy();

    stagePicked(file('template.pptx', 7));
    await screen.findByRole('alertdialog');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(within(screen.getByRole('list')).getByText('5 B')).toBeTruthy();
  });

  it.each([
    ['/abs.md', '/abs.md: a path can\'t start with /.'],
    ['a/../b.md', 'a/../b.md: a path can\'t have empty, . or .. parts.'],
    ['a\\b.md', 'a\\b.md: use forward slashes (/) in a path.'],
    ['SKILL.md', "SKILL.md is the skill's own file. Use another name."],
  ])('refuses the path %s as it is added', (path, said) => {
    openCreate();
    addText(path);
    expect(screen.getByRole('alert').textContent).toBe(said);
    expect(screen.queryByRole('list')).toBeNull();
  });

  it('refuses a file over 25 MB and files over 50 MB together, SKILL.md counted', () => {
    openCreate();
    stagePicked(file('huge.bin', 25 * MiB + 1));
    expect(screen.getByRole('alert').textContent).toBe('assets/huge.bin is larger than 25 MB.');
    stagePicked(file('a.bin', 25 * MiB));
    stagePicked(file('b.bin', 25 * MiB));
    expect(screen.getByRole('alert').textContent).toBe("A skill's files and SKILL.md can be at most 50 MB together.");
    expect(screen.getByRole('tab', { name: 'Resources (1)' })).toBeTruthy();
  });

  it('refuses a 500th file', () => {
    openCreate();
    stagePicked(...Array.from({ length: 499 }, (_, i) => file(`f${i}.md`, 1)));
    expect(screen.getByRole('tab', { name: 'Resources (499)' })).toBeTruthy();
    stagePicked(file('one-more.md', 1));
    expect(screen.getByRole('alert').textContent).toBe('A skill can have at most 499 files.');
  });

  it('creates the skill and its files in one request, shows the progress, and closes', async () => {
    let finish: (value: unknown) => void = () => undefined;
    mocks.api.createSkillWithFiles.mockImplementation((_payload, _staged, onProgress: (n: number) => void) => {
      onProgress(0.5);
      return new Promise((resolve) => {
        finish = resolve;
      });
    });
    openCreate();
    addText('notes.md', 'notes');
    const template = file('template.pptx');
    stagePicked(template);
    fireEvent.click(createButton());

    await waitFor(() => expect(createButton().textContent).toContain('Uploading 50%'));
    expect(mocks.api.createSkillWithFiles).toHaveBeenCalledTimes(1);
    const [payload, staged] = mocks.api.createSkillWithFiles.mock.calls[0];
    expect(payload).toMatchObject({ name: 'deck', description: 'Builds decks', body: 'Use the template.' });
    expect(staged).toEqual([
      { path: 'notes.md', text: 'notes', file: undefined },
      { path: 'assets/template.pptx', file: template, text: undefined },
    ]);
    expect(mocks.api.createSkill).not.toHaveBeenCalled();

    await act(async () => finish({ name: 'deck' }));
    await waitFor(() => expect(useSkillsStore.getState().editorOpen).toBe(false));
    expect(mocks.toast.success).toHaveBeenCalled();
    expect(mocks.api.getSkill).not.toHaveBeenCalled();
  });

  it('marks a refused file where it is listed, with the server\'s reason, and keeps the form as it is', async () => {
    mocks.api.createSkillWithFiles.mockRejectedValue(
      apiFailure(415, { detail: { message: 'assets/form.pdf: Only text files can be added to a skill.', path: 'assets/form.pdf' } }),
    );
    openCreate();
    addText('notes.md', 'notes');
    stagePicked(file('form.pdf'));
    fireEvent.click(createButton());

    const rows = await screen.findAllByRole('listitem');
    await waitFor(() => expect(within(rows[1]).getByRole('alert').textContent).toBe('assets/form.pdf: Only text files can be added to a skill.'));
    expect(within(rows[0]).queryByRole('alert')).toBeNull();
    const state = useSkillsStore.getState();
    expect([state.editorOpen, state.editingSkillName]).toEqual([true, null]);
    expect(screen.getByRole('tab', { name: 'Resources (2)' })).toBeTruthy();
    expect(mocks.toast.error).toHaveBeenCalledWith("assets/form.pdf couldn't be added, so the skill wasn't created");
    expect(createButton().textContent).toBe('Create');
  });

  it('says Creating… once every file is sent, and announces the progress politely', async () => {
    let send: (n: number) => void = () => undefined;
    let finish: (value: unknown) => void = () => undefined;
    mocks.api.createSkillWithFiles.mockImplementation((_payload, _staged, onProgress: (n: number) => void) => {
      send = onProgress;
      return new Promise((resolve) => {
        finish = resolve;
      });
    });
    openCreate();
    addText('notes.md', 'notes');
    fireEvent.click(createButton());
    const status = screen.getByTestId('skill-save-progress');
    expect(status.getAttribute('aria-live')).toBe('polite');

    act(() => send(0.37));
    expect(createButton().textContent).toContain('Uploading 37%');
    expect(status.textContent).toBe('Uploading 30%'); // a tenth of the way at a time
    act(() => send(1));
    expect(createButton().textContent).toContain('Creating…');
    expect(status.textContent).toBe('Creating…');

    await act(async () => finish({ name: 'deck' }));
    await waitFor(() => expect(useSkillsStore.getState().editorOpen).toBe(false));
  });

  it("can't be closed while it creates, and says why", async () => {
    let finish: (value: unknown) => void = () => undefined;
    mocks.api.createSkillWithFiles.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    openCreate();
    addText('notes.md', 'notes');
    fireEvent.click(createButton());
    await waitFor(() => expect(createButton().textContent).toContain('Uploading'));

    fireEvent.keyDown(window, { key: 'Escape' });
    const close = screen.getByRole('button', { name: 'Close' });
    expect(close.hasAttribute('disabled')).toBe(true);
    fireEvent.click(close);
    const cancel = screen.getByRole('button', { name: 'Cancel' });
    expect(cancel.hasAttribute('disabled')).toBe(true);
    fireEvent.click(cancel);
    expect(useSkillsStore.getState().editorOpen).toBe(true);
    // The tooltip of a disabled close button sits on its wrapper, which can take focus.
    fireEvent.focus(close.parentElement!);
    expect((await screen.findAllByText("The skill is being saved. You can close this once it's done.")).length).toBeGreaterThan(0);

    await act(async () => finish({ name: 'deck' }));
    await waitFor(() => expect(useSkillsStore.getState().editorOpen).toBe(false));
  });

  it('leaves the editor as it is when it was closed or opened again while the create ran', async () => {
    const finishes: ((value: unknown) => void)[] = [];
    mocks.api.createSkillWithFiles.mockImplementation(() => new Promise((resolve) => { finishes.push(resolve); }));
    openCreate();
    addText('notes.md', 'notes');
    fireEvent.click(createButton());
    await waitFor(() => expect(finishes).toHaveLength(1));
    // Elsewhere in the app, a new draft is started in the same editor.
    act(() => {
      useSkillsStore.getState().closeEditor();
      useSkillsStore.getState().openCreateEditor();
    });
    await act(async () => finishes[0]({ name: 'deck' }));
    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalled());
    const state = useSkillsStore.getState();
    expect([state.editorOpen, state.editingSkillName]).toEqual([true, null]);
  });

  it.each([
    [409, { detail: 'Skill name is unavailable' }, 'Skill name is unavailable'],
    [400, { detail: "Resource paths 'a.md' and 'A.md' differ only by case or form" }, "Resource paths 'a.md' and 'A.md' differ only by case or form"],
    [413, { detail: 'The upload is too large.' }, 'The upload is too large.'],
  ])('says what the server said for a %s that names no file', async (status, body, said) => {
    mocks.api.createSkillWithFiles.mockRejectedValue(apiFailure(status, body));
    openCreate();
    addText('notes.md', 'notes');
    fireEvent.click(createButton());
    await waitFor(() =>
      expect(mocks.toast.error).toHaveBeenCalledWith(
        'Failed to create skill',
        expect.objectContaining({ description: expect.stringContaining(said) }),
      ),
    );
    expect(within(screen.getByRole('list')).queryByRole('alert')).toBeNull();
    expect(useSkillsStore.getState().editingSkillName).toBeNull();
  });

  it('stages paths in NFC form, as the server keys them', () => {
    openCreate();
    stagePicked(file('café.md'));
    expect(mocks.upload.props?.existingPaths).toEqual(['assets/café.md']);
  });

  it.each([
    [`${'a/'.repeat(127)}abc`, 'a path can be at most 255 characters long.'],
    ['notes‮.md', "a path can't have control or invisible characters."],
    ['no​tes.md', "a path can't have control or invisible characters."],
    ['tab\there.md', "a path can't have control or invisible characters."],
    [`${'d/'.repeat(32)}x.md`, 'a path can be at most 32 folders deep.'],
  ])('refuses the path %j as the server would', (path, said) => {
    openCreate();
    addText(path);
    expect(screen.getByRole('alert').textContent).toBe(`${path}: ${said}`);
    expect(screen.queryByRole('list')).toBeNull();
  });

  it('refuses skill.md in any case, and two paths a skill would hold as one file', () => {
    openCreate();
    addText('Skill.MD');
    expect(screen.getByRole('alert').textContent).toBe("SKILL.md is the skill's own file. Use another name.");
    addText('notes.md');
    addText('NOTES.md');
    expect(screen.getByRole('alert').textContent).toBe(
      "NOTES.md and notes.md differ only in case or Unicode form, so a skill can't hold both.",
    );
    expect(screen.getByRole('tab', { name: 'Resources (1)' })).toBeTruthy();
  });

  it('creates a skill without files as before, and closes', async () => {
    openCreate('content');
    fireEvent.click(createButton());
    await waitFor(() => expect(mocks.api.createSkill).toHaveBeenCalledTimes(1));
    expect(mocks.api.createSkillWithFiles).not.toHaveBeenCalled();
    await waitFor(() => expect(useSkillsStore.getState().editorOpen).toBe(false));
  });

  it('says a required field is empty only once the author has typed in it and cleared it', () => {
    act(() => {
      useSkillsStore.setState({ editorOpen: true, editingSkillName: null, editorTab: 'content', editorPrefill: null });
    });
    renderInTheme(<SkillEditorPanel />);
    expect(screen.queryByText('This field is required')).toBeNull();
    expect(screen.queryByText(/^Required:/)).toBeNull();
    expect(createButton().hasAttribute('disabled')).toBe(true);

    // Clicking past the fields, as to a tab, says nothing.
    fireEvent.blur(screen.getByPlaceholderText('e.g. pdf-table-extractor'));
    fireEvent.blur(screen.getByPlaceholderText(/^What this skill does/));
    expect(screen.queryByText('This field is required')).toBeNull();

    const nameField = screen.getByPlaceholderText('e.g. pdf-table-extractor');
    fireEvent.change(nameField, { target: { value: 'x' } });
    fireEvent.change(nameField, { target: { value: '' } });
    expect(screen.getAllByText('This field is required')).toHaveLength(1);
    const description = screen.getByPlaceholderText(/^What this skill does/);
    fireEvent.change(description, { target: { value: 'x' } });
    fireEvent.change(description, { target: { value: '' } });
    expect(screen.getAllByText('This field is required')).toHaveLength(2);
  });
});
