/** The Labs "Delete old chats" section: shows what is saved, saves the whole retention object, asks before deleting. */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { ChatRetentionSection } from '../components/chat-retention-section';
import { ErrorType } from '@/lib/api/api-error';
import { LabsApi, type DataRetentionPayload } from '../api';

vi.mock('../api', async (importOriginal) => {
  const real = await importOriginal<typeof import('../api')>();
  return { ...real, LabsApi: { ...real.LabsApi, saveSettings: vi.fn() } };
});

const save = vi.mocked(LabsApi.saveSettings);
const SAVED: DataRetentionPayload = {
  softDeleteGraceDays: 60,
  chatRetentionDays: 365,
  tasks: { conversationPurge: { enabled: true, dryRun: false } },
};

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
beforeEach(() => save.mockReset().mockResolvedValue([]));
afterEach(cleanup);

const show = (retention: DataRetentionPayload | null, onSaved = vi.fn(), editable = true) => {
  render(
    <Theme>
      <ChatRetentionSection retention={retention} editable={editable} onSaved={onSaved} />
    </Theme>,
  );
  return onSaved;
};
const toggle = (id: string) => fireEvent.click(screen.getByTestId(id));
const saveButton = () => screen.getByTestId('chat-retention-save') as HTMLButtonElement;

describe('ChatRetentionSection', () => {
  it('shows nothing when the server sends no retention settings', () => {
    show(null);
    expect(screen.queryByTestId('labs-chat-retention')).toBeNull();
  });

  it('is off by default: the switch is off, no days field, nothing to save', () => {
    show(SAVED);
    expect(screen.getByTestId('chat-retention-enabled').getAttribute('aria-checked')).toBe('false');
    expect(screen.queryByTestId('chat-retention-days')).toBeNull();
    expect(saveButton().disabled).toBe(true);
  });

  it('turning it on starts with the preview, and saves all of what it read with only its own fields changed', async () => {
    const onSaved = show(SAVED);
    toggle('chat-retention-enabled');
    expect(screen.getByTestId('chat-retention-dry-run').getAttribute('aria-checked')).toBe('true');
    fireEvent.change(screen.getByTestId('chat-retention-days'), { target: { value: '90' } });
    fireEvent.click(saveButton());
    // Turning it on is asked about, even as a preview: nothing is sent until it is confirmed.
    expect(save).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByText('Turn on preview'));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    const sent = save.mock.calls[0][0].dataRetention;
    expect(sent).toEqual({
      softDeleteGraceDays: 60,
      chatRetentionDays: 90,
      tasks: {
        conversationPurge: { enabled: true, dryRun: false },
        chatRetention: { enabled: true, dryRun: true },
      },
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(sent));
  });

  it('starts with the preview every time it is turned on, even when it was saved off as a live task before', () => {
    show({ ...SAVED, chatRetentionDays: 90, tasks: { chatRetention: { enabled: false, dryRun: false } } });
    toggle('chat-retention-enabled');
    expect(screen.getByTestId('chat-retention-dry-run').getAttribute('aria-checked')).toBe('true');
  });

  it('turning a saved live task off and on again in one edit keeps it as saved', () => {
    show({ ...SAVED, chatRetentionDays: 90, tasks: { chatRetention: { enabled: true, dryRun: false } } });
    toggle('chat-retention-enabled');
    toggle('chat-retention-enabled');
    expect(screen.getByTestId('chat-retention-dry-run').getAttribute('aria-checked')).toBe('false');
    expect(saveButton().disabled).toBe(true);
  });

  it('asks before turning it on, saying a preview only counts, and sends nothing when it is cancelled', async () => {
    show(SAVED);
    toggle('chat-retention-enabled');
    fireEvent.click(saveButton());
    expect(await screen.findByText('Turn on the preview?')).toBeTruthy();
    expect(screen.getByText(/only counts the chats not used for 365 days/i)).toBeTruthy();
    fireEvent.click(screen.getByText(/^cancel$/i));
    await waitFor(() => expect(screen.queryByText('Turn on the preview?')).toBeNull());
    expect(save).not.toHaveBeenCalled();
  });

  it('turning it on straight to real deletion asks with the deletion wording', async () => {
    show(SAVED);
    toggle('chat-retention-enabled');
    toggle('chat-retention-dry-run');
    fireEvent.click(saveButton());
    expect(await screen.findByText('Delete old chats?')).toBeTruthy();
    expect(screen.getByText(/will be deleted for everyone/i)).toBeTruthy();
    expect(save).not.toHaveBeenCalled();
  });

  it('asks before turning on real deletion, and sends nothing until confirmed', async () => {
    show({ ...SAVED, chatRetentionDays: 90, tasks: { chatRetention: { enabled: true, dryRun: true } } });
    toggle('chat-retention-dry-run');
    fireEvent.click(saveButton());
    expect(save).not.toHaveBeenCalled();
    expect(await screen.findByText('Delete old chats?')).toBeTruthy();
    expect(screen.getByText(/not used for 90 days will be deleted/i)).toBeTruthy();
    fireEvent.click(screen.getByText('Turn on deletion'));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][0].dataRetention?.tasks?.chatRetention).toEqual({ enabled: true, dryRun: false });
  });

  it('does not ask when the change deletes nothing more (turning it off)', async () => {
    show({ ...SAVED, chatRetentionDays: 90, tasks: { chatRetention: { enabled: true, dryRun: false } } });
    toggle('chat-retention-enabled');
    fireEvent.click(saveButton());
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('Delete old chats?')).toBeNull();
    expect(save.mock.calls[0][0].dataRetention?.tasks?.chatRetention).toEqual({ enabled: false, dryRun: false });
  });

  it('refuses days outside 7 to 3650 and does not save', () => {
    show({ ...SAVED, tasks: { chatRetention: { enabled: true, dryRun: true } } });
    for (const bad of ['6', '3651', '', 'abc']) {
      fireEvent.change(screen.getByTestId('chat-retention-days'), { target: { value: bad } });
      expect(screen.getByText(/whole number from 7 to 3650/i), bad).toBeTruthy();
      expect(saveButton().disabled, bad).toBe(true);
    }
    expect(save).not.toHaveBeenCalled();
  });

  it('is read-only with a note when this account may not change it: what is saved shows, nothing can be changed or saved', () => {
    show({ ...SAVED, chatRetentionDays: 90, tasks: { chatRetention: { enabled: true, dryRun: true } } }, vi.fn(), false);
    expect(screen.getByTestId('chat-retention-read-only')).toBeTruthy();
    expect(screen.getByTestId('chat-retention-enabled').getAttribute('aria-checked')).toBe('true');
    expect((screen.getByTestId('chat-retention-enabled') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('chat-retention-days') as HTMLInputElement).value).toBe('90');
    expect((screen.getByTestId('chat-retention-days') as HTMLInputElement).readOnly).toBe(true);
    expect((screen.getByTestId('chat-retention-dry-run') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByTestId('chat-retention-save')).toBeNull();
    fireEvent.click(screen.getByTestId('chat-retention-enabled'));
    expect(screen.getByTestId('chat-retention-enabled').getAttribute('aria-checked')).toBe('true');
    expect(save).not.toHaveBeenCalled();
  });

  it('shows no note and every control when it can be changed', () => {
    show(SAVED);
    expect(screen.queryByTestId('chat-retention-read-only')).toBeNull();
    expect((screen.getByTestId('chat-retention-enabled') as HTMLButtonElement).disabled).toBe(false);
    expect(screen.getByTestId('chat-retention-save')).toBeTruthy();
  });

  it("shows the server's refusal and keeps what was typed", async () => {
    save.mockRejectedValueOnce({
      type: ErrorType.AUTHORIZATION_ERROR,
      statusCode: 403,
      message: 'You are not allowed to change this setting.',
    });
    show({ ...SAVED, tasks: { chatRetention: { enabled: true, dryRun: true } } });
    fireEvent.change(screen.getByTestId('chat-retention-days'), { target: { value: '30' } });
    fireEvent.click(saveButton());
    expect((await screen.findByTestId('chat-retention-error')).textContent).toContain(
      'You are not allowed to change this setting.',
    );
    expect((screen.getByTestId('chat-retention-days') as HTMLInputElement).value).toBe('30');
  });
  it('locks the inputs while a save is under way, so a newer draft is not overwritten', async () => {
    let finish: (v: unknown) => void = () => {};
    save.mockReturnValueOnce(new Promise((r) => { finish = r; }));
    show({ ...SAVED, tasks: { chatRetention: { enabled: true, dryRun: true } } });
    fireEvent.change(screen.getByTestId('chat-retention-days'), { target: { value: '30' } });
    fireEvent.click(saveButton());
    await waitFor(() =>
      expect((screen.getByTestId('chat-retention-days') as HTMLInputElement).readOnly).toBe(true),
    );
    expect((screen.getByTestId('chat-retention-enabled') as HTMLButtonElement).disabled).toBe(true);
    finish(undefined);
  });
});
