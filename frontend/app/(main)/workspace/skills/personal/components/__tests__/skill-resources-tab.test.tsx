import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

const mocks = vi.hoisted(() => ({
  api: { writeResource: vi.fn(), removeResource: vi.fn(), downloadResource: vi.fn(), getSkill: vi.fn(), getResource: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/loading-button', () => ({
  LoadingButton: ({ children, onClick, disabled }: { children: React.ReactNode; onClick?: (e: React.MouseEvent) => void; disabled?: boolean }) => (
    <button onClick={onClick} disabled={disabled}>{children}</button>
  ),
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: mocks.toast }));
vi.mock('../../api', () => ({ SkillsApi: mocks.api, isSkillConflictError: () => false }));

import { PREVIEW_MAX_CHARS, ResourcesTab } from '../skill-editor-panel';
import { SkillFileUpload } from '../skill-file-upload';

const RESOURCES = { files: ['notes.md'], assets: ['assets/template.pptx'] };

function renderTab(props: Partial<React.ComponentProps<typeof ResourcesTab>> = {}) {
  const onRefresh = vi.fn().mockResolvedValue(undefined);
  renderInTheme(<ResourcesTab skillName="deck" resources={RESOURCES} readOnly={false} onRefresh={onRefresh} {...props} />);
  return { onRefresh };
}

function addText(path: string, content: string) {
  const [pathField, contentField] = screen.getAllByRole('textbox');
  fireEvent.change(pathField, { target: { value: path } });
  fireEvent.change(contentField, { target: { value: content } });
  fireEvent.click(screen.getByRole('button', { name: 'Add resource' }));
}

beforeEach(() => {
  installBrowserShims();
  for (const fn of Object.values(mocks.api)) fn.mockReset();
  mocks.api.writeResource.mockResolvedValue(undefined);
  mocks.toast.success.mockReset();
  mocks.toast.error.mockReset();
});
afterEach(cleanup);

describe('ResourcesTab', () => {
  it('adds a text file at a new path at once', async () => {
    const { onRefresh } = renderTab();
    addText('references/new.md', 'hello');
    await waitFor(() => expect(mocks.api.writeResource).toHaveBeenCalledWith('deck', 'references/new.md', 'hello'));
    expect(onRefresh).toHaveBeenCalled();
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('asks before text replaces a file that is there, a template included, and writes nothing on cancel', async () => {
    renderTab();
    addText('assets/template.pptx', 'oops');

    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('assets/template.pptx');
    expect(mocks.api.writeResource).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(mocks.api.writeResource).not.toHaveBeenCalled();
  });

  it('replaces it once when confirmed', async () => {
    renderTab();
    addText('notes.md', 'new notes');
    await screen.findByRole('alertdialog');
    fireEvent.click(screen.getByRole('button', { name: 'Replace' }));
    await waitFor(() => expect(mocks.api.writeResource).toHaveBeenCalledTimes(1));
    expect(mocks.api.writeResource).toHaveBeenCalledWith('deck', 'notes.md', 'new notes');
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(mocks.toast.success).toHaveBeenCalledWith('Replaced notes.md');
  });

  it('asks before it deletes a file, deletes nothing on cancel, and says so once deleted', async () => {
    mocks.api.removeResource.mockResolvedValue(undefined);
    const { onRefresh } = renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Remove notes.md' }));
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('Delete notes.md?');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(mocks.api.removeResource).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Remove notes.md' }));
    await screen.findByRole('alertdialog');
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(mocks.api.removeResource).toHaveBeenCalledWith('deck', 'notes.md'));
    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalledWith('Removed notes.md'));
    expect(onRefresh).toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
  });

  it('shows a text file read-only when it is clicked, a binary one only downloads', async () => {
    mocks.api.getResource.mockResolvedValue('# Notes\nhello');
    renderTab({ readOnly: true });
    expect(screen.queryByRole('button', { name: 'View assets/template.pptx' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'View notes.md' }));
    await waitFor(() => expect(mocks.api.getResource).toHaveBeenCalledWith('deck', 'notes.md'));
    expect((await screen.findByTestId('skill-text-viewer')).textContent).toBe('# Notes\nhello');
    expect(screen.getByRole('alertdialog').textContent).toContain('notes.md');
  });

  it('shows only the start of a long text file, and says so', async () => {
    mocks.api.getResource.mockResolvedValue('x'.repeat(PREVIEW_MAX_CHARS + 10));
    renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'View notes.md' }));
    const viewer = await screen.findByTestId('skill-text-viewer');
    expect(viewer.textContent).toHaveLength(PREVIEW_MAX_CHARS);
    expect(screen.getByText('Showing the first 200 KB. Download the file to see all of it.')).toBeTruthy();
  });

  it('says so when a file cannot be shown', async () => {
    mocks.api.getResource.mockRejectedValue(new Error('network'));
    renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'View notes.md' }));
    await waitFor(() => expect(mocks.toast.error).toHaveBeenCalledWith("Couldn't open the file", expect.objectContaining({ description: expect.any(String) })));
    expect(screen.queryByTestId('skill-text-viewer')).toBeNull();
  });

  it('downloads any file, a binary template included, as its bytes', async () => {
    const blob = new Blob([new Uint8Array([0x50, 0x4b, 3, 4])], { type: 'application/vnd.openxmlformats-officedocument.presentationml.presentation' });
    mocks.api.downloadResource.mockResolvedValue(blob);
    const createObjectURL = vi.fn(() => 'blob:template');
    URL.createObjectURL = createObjectURL as never;
    URL.revokeObjectURL = vi.fn() as never;
    const clicked: string[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      clicked.push(this.download);
    });
    renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Download assets/template.pptx' }));

    await waitFor(() => expect(mocks.api.downloadResource).toHaveBeenCalledWith('deck', 'assets/template.pptx'));
    expect(createObjectURL).toHaveBeenCalledWith(blob);
    expect(clicked).toEqual(['template.pptx']);
    click.mockRestore();
  });

  it('says so when a download fails', async () => {
    mocks.api.downloadResource.mockRejectedValue(new Error('network'));
    renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Download notes.md' }));
    await waitFor(() => expect(mocks.toast.error).toHaveBeenCalledWith("Couldn't download the file", expect.objectContaining({ description: expect.any(String) })));
  });

  it('shows a file\'s stored warning and asks before downloading it, downloading nothing on cancel', async () => {
    mocks.api.downloadResource.mockResolvedValue(new Blob(['x']));
    URL.createObjectURL = vi.fn(() => 'blob:x') as never;
    URL.revokeObjectURL = vi.fn() as never;
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const warning = 'contains macros; macros are removed from generated files';
    renderTab({ fileWarnings: { 'assets/template.pptx': warning } });
    expect(screen.getByText(`⚠ ${warning}`)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Download assets/template.pptx' }));
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain(warning);
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(mocks.api.downloadResource).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Download assets/template.pptx' }));
    await screen.findByRole('alertdialog');
    fireEvent.click(screen.getByRole('button', { name: 'Download' }));
    await waitFor(() => expect(mocks.api.downloadResource).toHaveBeenCalledWith('deck', 'assets/template.pptx'));
    // A file without a warning downloads at once.
    fireEvent.click(screen.getByRole('button', { name: 'Download notes.md' }));
    await waitFor(() => expect(mocks.api.downloadResource).toHaveBeenCalledWith('deck', 'notes.md'));
    click.mockRestore();
  });

  it('a read-only viewer can download but not change the files', () => {
    renderTab({ readOnly: true });
    expect(screen.getByRole('button', { name: 'Download assets/template.pptx' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Remove' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add resource' })).toBeNull();
  });
});

describe('SkillFileUpload in this build', () => {
  it('renders nothing: skill files are text here', () => {
    const { container } = renderInTheme(
      <SkillFileUpload skillName="deck" existingPaths={[]} onUploaded={async () => undefined} />,
    );
    expect(container.querySelector('input[type="file"]')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });
});
