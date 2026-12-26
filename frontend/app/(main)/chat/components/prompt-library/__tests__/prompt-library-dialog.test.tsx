import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor, within, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { useUserStore } from '@/lib/store/user-store';
import { PromptLibraryDialog } from '../prompt-library-dialog';
import { PromptLibraryApi, type LibraryPrompt } from '../api';

const ME = 'me';

const prompt = (over: Partial<LibraryPrompt> = {}): LibraryPrompt => ({
  _id: 'p1',
  orgId: 'o',
  createdBy: ME,
  title: 'Weekly bugs',
  content: 'Summarise open bugs',
  visibility: 'private',
  createdAt: '2026-01-01T00:00:00.000Z',
  updatedAt: '2026-01-01T00:00:00.000Z',
  ...over,
});

const pageOf = (prompts: LibraryPrompt[], page = 1, totalPages = 1) => ({
  prompts,
  pagination: { page, limit: 20, totalCount: prompts.length, totalPages },
});

function asUser(isAdmin: boolean | null) {
  useUserStore.setState({ profile: { userId: ME, isAdmin } as never });
}

function open(draft = '') {
  const onInsert = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <Theme>
      <PromptLibraryDialog open draft={draft} onInsert={onInsert} onOpenChange={onOpenChange} />
    </Theme>,
  );
  return { onInsert, onOpenChange };
}

const button = (name: string) => screen.queryByRole('button', { name });
const row = () => screen.findByTestId('prompt-row');

beforeEach(() => {
  asUser(false);
  vi.spyOn(PromptLibraryApi, 'list').mockResolvedValue(pageOf([prompt()]));
  for (const method of ['create', 'update', 'remove', 'publish', 'unpublish'] as const) {
    vi.spyOn(PromptLibraryApi, method).mockResolvedValue(undefined as never);
  }
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('PromptLibraryDialog', () => {
  it('lists my prompts, and the org ones on the other tab', async () => {
    open();
    await row();
    expect(PromptLibraryApi.list).toHaveBeenLastCalledWith('mine', '', 1, expect.anything());
    fireEvent.click(screen.getByRole('radio', { name: 'Org prompts' }));
    await waitFor(() => expect(PromptLibraryApi.list).toHaveBeenLastCalledWith('org', '', 1, expect.anything()));
  });

  it('inserts the exact text of the chosen prompt and closes', async () => {
    const content = '  keep <b>this</b>\n  as text';
    vi.mocked(PromptLibraryApi.list).mockResolvedValue(pageOf([prompt({ content })]));
    const { onInsert, onOpenChange } = open();
    await row();
    // rendered as text: no element is created from the markup
    expect(screen.getByTestId('prompt-row').querySelector('b')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Use prompt: Weekly bugs' }));
    expect(onInsert).toHaveBeenCalledWith(content);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('saves the composer text as a new prompt', async () => {
    open('my draft');
    await row();
    fireEvent.click(screen.getByRole('button', { name: /Save current text/ }));
    const save = screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    expect((screen.getByLabelText('Prompt') as HTMLTextAreaElement).value).toBe('my draft');
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: '  Mine  ' } });
    fireEvent.click(save);
    await waitFor(() => expect(PromptLibraryApi.create).toHaveBeenCalledWith({ title: 'Mine', content: 'my draft' }));
  });

  it('locks the fields while a save is on its way, so nothing typed then is lost', async () => {
    let finish: () => void = () => {};
    vi.mocked(PromptLibraryApi.create).mockReturnValue(new Promise((resolve) => { finish = () => resolve(prompt()); }));
    open('my draft');
    await row();
    fireEvent.click(screen.getByRole('button', { name: /Save current text/ }));
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Mine' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect((screen.getByLabelText('Prompt') as HTMLTextAreaElement).disabled).toBe(true));
    expect((screen.getByLabelText('Title') as HTMLInputElement).disabled).toBe(true);
    await act(async () => finish());
  });

  it('refuses text over the limit without cutting it', async () => {
    open('x'.repeat(10_001));
    await row();
    fireEvent.click(screen.getByRole('button', { name: /Save current text/ }));
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'T' } });
    expect((screen.getByLabelText('Prompt') as HTMLTextAreaElement).value).toHaveLength(10_001);
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('keeps what was typed when saving fails', async () => {
    vi.mocked(PromptLibraryApi.update).mockRejectedValue(new Error('no'));
    open();
    await row();
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'New name' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(PromptLibraryApi.update).toHaveBeenCalled());
    await waitFor(() => expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false));
    expect((screen.getByLabelText('Title') as HTMLInputElement).value).toBe('New name');
  });

  it('deletes only after a confirmation', async () => {
    open();
    await row();
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    expect(PromptLibraryApi.remove).not.toHaveBeenCalled();
    const confirm = screen.getByRole('alert');
    fireEvent.click(within(confirm).getByRole('button', { name: 'Cancel' }));
    expect(PromptLibraryApi.remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    fireEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(PromptLibraryApi.remove).toHaveBeenCalledWith('p1'));
    await waitFor(() => expect(PromptLibraryApi.list).toHaveBeenCalledTimes(2));
  });

  it('offers publish to an admin on their own private prompt, with a warning first', async () => {
    asUser(true);
    open();
    await row();
    fireEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(screen.getByRole('alert').textContent).toContain('Everyone in your organization');
    expect(PromptLibraryApi.publish).not.toHaveBeenCalled();
    fireEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(PromptLibraryApi.publish).toHaveBeenCalledWith('p1'));
  });

  it.each([false, null])('offers no publish when admin is %s', async (isAdmin) => {
    asUser(isAdmin);
    open();
    await row();
    expect(button('Publish')).toBeNull();
    expect(button('Edit')).not.toBeNull();
  });

  it('gives a member nothing but "use" on a published prompt', async () => {
    vi.mocked(PromptLibraryApi.list).mockResolvedValue(pageOf([prompt({ visibility: 'org', createdBy: 'someone' })]));
    open();
    await row();
    for (const name of ['Publish', 'Unpublish', 'Edit', 'Delete']) expect(button(name)).toBeNull();
    expect(button('Use prompt: Weekly bugs')).not.toBeNull();
  });

  it('warns an admin unpublishing another person’s prompt that it will disappear for them', async () => {
    asUser(true);
    vi.mocked(PromptLibraryApi.list).mockResolvedValue(pageOf([prompt({ visibility: 'org', createdBy: 'someone' })]));
    open();
    await row();
    expect(button('Publish')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Unpublish' }));
    expect(screen.getByRole('alert').textContent).toContain('you will no longer see it');
    fireEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Unpublish' }));
    await waitFor(() => expect(PromptLibraryApi.unpublish).toHaveBeenCalledWith('p1'));
  });

  it('searches after a pause, and says when nothing matches', async () => {
    open();
    await row();
    vi.mocked(PromptLibraryApi.list).mockResolvedValue(pageOf([]));
    fireEvent.change(screen.getByRole('textbox', { name: 'Search prompts' }), { target: { value: ' zz ' } });
    await screen.findByText('No matching prompts.');
    expect(PromptLibraryApi.list).toHaveBeenLastCalledWith('mine', 'zz', 1, expect.anything());
  });

  it('loads more pages without repeating a prompt', async () => {
    vi.mocked(PromptLibraryApi.list)
      .mockResolvedValueOnce(pageOf([prompt()], 1, 2))
      .mockResolvedValueOnce(pageOf([prompt(), prompt({ _id: 'p2', title: 'Second' })], 2, 2));
    open();
    await row();
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(screen.getAllByTestId('prompt-row')).toHaveLength(2));
    expect(button('Load more')).toBeNull();
  });

  it('drops a “load more” answer that arrives after the list was replaced', async () => {
    let answer: (value: ReturnType<typeof pageOf>) => void = () => {};
    vi.mocked(PromptLibraryApi.list)
      .mockResolvedValueOnce(pageOf([prompt()], 1, 2))
      .mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }))
      .mockResolvedValue(pageOf([prompt({ _id: 'o1', title: 'Org one', visibility: 'org' })]));
    open();
    await row();
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    fireEvent.click(screen.getByRole('radio', { name: 'Org prompts' }));
    await screen.findByText('Org one');
    await act(async () => {
      answer(pageOf([prompt({ _id: 'late', title: 'Late one' })], 2, 2));
    });
    expect(screen.queryByText('Late one')).toBeNull();
    expect(screen.getAllByTestId('prompt-row')).toHaveLength(1);
  });

  it('can retry a list that failed to load', async () => {
    vi.mocked(PromptLibraryApi.list).mockRejectedValueOnce(new Error('down'));
    open();
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    await row();
  });

  it('does not let a paste or drop reach the composer around it', async () => {
    const onPaste = vi.fn();
    const onDrop = vi.fn();
    render(
      <Theme>
        <div onPaste={onPaste} onDrop={onDrop}>
          <PromptLibraryDialog open draft="" onInsert={vi.fn()} onOpenChange={vi.fn()} />
        </div>
      </Theme>,
    );
    await row();
    const search = screen.getByRole('textbox', { name: 'Search prompts' });
    fireEvent.paste(search);
    fireEvent.drop(search);
    expect(onPaste).not.toHaveBeenCalled();
    expect(onDrop).not.toHaveBeenCalled();
  });
});
