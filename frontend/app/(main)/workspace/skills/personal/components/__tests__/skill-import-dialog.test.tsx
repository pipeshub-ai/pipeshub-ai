import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { apiFailure, installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

const mocks = vi.hoisted(() => ({
  api: { previewNpmImport: vi.fn(), saveNpmImport: vi.fn(), previewUrlImport: vi.fn(), listSkills: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn() },
  store: { importDialogOpen: true, closeImportDialog: vi.fn(), setSkills: vi.fn() },
}));

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/loading-button', () => ({
  LoadingButton: ({ children, onClick, disabled }: { children: React.ReactNode; onClick?: () => void; disabled?: boolean }) => (
    <button onClick={onClick} disabled={disabled}>{children}</button>
  ),
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: mocks.toast }));
vi.mock('../../api', async (importOriginal) => ({ ...(await importOriginal<typeof import('../../api')>()), SkillsApi: mocks.api }));
vi.mock('../../store', () => ({ useSkillsStore: () => mocks.store }));

import { SkillImportDialog } from '../skill-import-dialog';

const preview = (name: string, digest: string) => ({
  name,
  description: 'd',
  version: '1.0.0',
  content: `---\nname: ${name}\n---\nbody`,
  resources: {},
  files: [],
  digest,
  warnings: [],
  skippedBinaryResources: [],
  sourceLabel: `npm:${name}`,
  findings: [],
});

beforeEach(() => {
  installBrowserShims();
  mocks.api.previewNpmImport.mockReset();
  mocks.api.previewUrlImport.mockReset();
  mocks.store.closeImportDialog.mockReset();
  mocks.api.saveNpmImport.mockReset().mockResolvedValue({ name: 'second', review: null });
  mocks.api.listSkills.mockReset().mockResolvedValue([]);
  mocks.toast.success.mockReset();
  mocks.toast.error.mockReset();
});
afterEach(cleanup);

describe('SkillImportDialog', () => {
  it('drops the preview when the source changes, so a save never pairs new input with an old digest', async () => {
    mocks.api.previewNpmImport
      .mockResolvedValueOnce(preview('first', 'sha256:first'))
      .mockResolvedValueOnce(preview('second', 'sha256:second'));
    renderInTheme(<SkillImportDialog />);
    const source = screen.getByRole('textbox');

    fireEvent.change(source, { target: { value: 'first' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    expect(await screen.findByRole('button', { name: 'Import skill' })).toBeTruthy();
    expect(screen.getAllByRole('textbox')).toHaveLength(2); // the source, and the name to save as

    fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: 'second' } });
    expect(screen.queryByRole('button', { name: 'Import skill' })).toBeNull();
    expect(screen.getAllByRole('textbox')).toHaveLength(1);

    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Import skill' }));
    await waitFor(() => expect(mocks.api.saveNpmImport).toHaveBeenCalledTimes(1));
    expect(mocks.api.saveNpmImport).toHaveBeenCalledWith('second', { digest: 'sha256:second', name: 'second' });
  });

  async function previewed(name = 'first') {
    mocks.api.previewNpmImport.mockResolvedValue(preview(name, `sha256:${name}`));
    renderInTheme(<SkillImportDialog />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: name } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    return screen.findByRole('button', { name: 'Import skill' });
  }

  it('a save refused because the source changed asks for a new preview, in the dialog', async () => {
    mocks.api.saveNpmImport.mockRejectedValue(apiFailure(409, { detail: 'The package changed since its preview.' }));
    fireEvent.click(await previewed());

    expect(await screen.findByText('The package changed since its preview.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Import skill' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Preview' })).toBeTruthy();
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.store.closeImportDialog).not.toHaveBeenCalled();
  });

  it.each([
    [403, 'You may not import skills.'],
    [503, 'Skill files are unavailable right now.'],
  ])('a save that fails with %s shows why, keeps the preview, and can be tried again', async (status, detail) => {
    mocks.api.saveNpmImport.mockRejectedValue(apiFailure(status, { detail }));
    fireEvent.click(await previewed());

    await waitFor(() =>
      expect(mocks.toast.error).toHaveBeenCalledWith(
        'Failed to import skill',
        expect.objectContaining({ description: expect.stringContaining(detail) }),
      ),
    );
    const again = screen.getByRole('button', { name: 'Import skill' });
    expect((again as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(again);
    await waitFor(() => expect(mocks.api.saveNpmImport).toHaveBeenCalledTimes(2));
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.store.closeImportDialog).not.toHaveBeenCalled();
  });

  it('a save that fails with no detail (a timeout, the network) says the import failed', async () => {
    mocks.api.saveNpmImport.mockRejectedValue(new Error('timeout of 180000ms exceeded'));
    fireEvent.click(await previewed());
    await waitFor(() => expect(mocks.toast.error).toHaveBeenCalledWith('Failed to import skill', expect.anything()));
  });

  it('switching to another source drops the preview', async () => {
    await previewed();
    fireEvent.mouseDown(screen.getByRole('tab', { name: 'URL' }), { button: 0 });
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Import skill' })).toBeNull());
  });

  it('counts every file of a package, binary ones included', async () => {
    mocks.api.previewNpmImport.mockResolvedValue({
      ...preview('deck', 'sha256:deck'),
      resources: { 'notes.md': 'n' },
      files: [
        { path: 'notes.md', size: 1, binary: false },
        { path: 'assets/template.pptx', size: 2048, binary: true },
        { path: 'assets/logo.png', size: 512, binary: true },
      ],
    });
    renderInTheme(<SkillImportDialog />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'deck' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    expect(await screen.findByText(/3 resources/)).toBeTruthy();
    const list = screen.getByRole('list', { name: 'Files in the package' });
    const rows = within(list).getAllByRole('listitem').map((row) => row.textContent);
    expect(rows).toEqual(['notes.md1 B', 'assets/template.pptx2.0 KB', 'assets/logo.png512 B']);
  });

  it('lists each refused file with its reason and imports without them only when the button says so', async () => {
    mocks.api.previewNpmImport.mockResolvedValue({
      ...preview('deck', 'sha256:deck'),
      files: [{ path: 'assets/deck.pptm', size: 2, binary: true, warning: 'contains macros; macros are removed from generated files' }],
      skippedBinaryResources: ['assets/setup.pptx'],
      refused: [{ path: 'assets/setup.pptx', reason: 'assets/setup.pptx: an executable program, not an Office file' }],
    });
    renderInTheme(<SkillImportDialog />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'deck' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    const refused = await screen.findByRole('list', { name: "Files that can't be imported" });
    expect(within(refused).getAllByRole('listitem').map((row) => row.textContent)).toEqual([
      'assets/setup.pptx: an executable program, not an Office file',
    ]);
    expect(screen.getByText(/contains macros; macros are removed from generated files/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Import skill' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Import without these files' }));
    await waitFor(() => expect(mocks.api.saveNpmImport).toHaveBeenCalledTimes(1));
    expect(mocks.api.saveNpmImport).toHaveBeenCalledWith('deck', { digest: 'sha256:deck', name: 'deck', acceptRefusals: true });
  });

  it.each([
    "'deck' is a built-in skill name.",
    'A skill named deck already exists.',
  ])('a save refused for its name (%s) keeps the preview, so it can be renamed and saved again', async (detail) => {
    mocks.api.saveNpmImport
      .mockRejectedValueOnce(apiFailure(409, { detail }))
      .mockResolvedValueOnce({ name: 'deck-2', review: null });
    fireEvent.click(await previewed('deck'));

    expect(await screen.findByText(detail)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Import skill' })).toBeTruthy();
    const name = screen.getAllByRole('textbox')[1];
    expect((name as HTMLInputElement).value).toBe('deck');

    fireEvent.change(name, { target: { value: 'deck-2' } });
    expect(screen.queryByText(detail)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Import skill' }));
    await waitFor(() => expect(mocks.api.saveNpmImport).toHaveBeenCalledTimes(2));
    expect(mocks.api.saveNpmImport).toHaveBeenLastCalledWith('deck', { digest: 'sha256:deck', name: 'deck-2' });
    await waitFor(() => expect(mocks.store.closeImportDialog).toHaveBeenCalled());
  });
});
