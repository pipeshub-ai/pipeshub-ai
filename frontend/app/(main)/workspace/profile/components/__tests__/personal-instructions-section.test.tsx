import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { useUserStore, type UserProfile } from '@/lib/store/user-store';
import en from '@/lib/i18n/locales/en-US.json';
import '@/lib/i18n';

const api = vi.hoisted(() => ({ getUser: vi.fn(), updatePersonalInstructions: vi.fn() }));
vi.mock('../../api', () => ({ ProfileApi: api }));

import { PersonalInstructionsSection } from '../personal-instructions-section';

const t = en.workspace.profile.personalInstructions;

afterEach(cleanup);
const profile = (personalInstructions: string | null | undefined): UserProfile =>
  ({ userId: 'u1', fullName: 'Asha', personalInstructions }) as UserProfile;
beforeEach(() => {
  // As the app leaves it before the profile read answers: nothing known.
  useUserStore.setState({ profile: null });
  api.getUser.mockReset();
  api.updatePersonalInstructions.mockReset();
});

const show = () =>
  render(
    <Theme>
      <PersonalInstructionsSection userId="u1" />
    </Theme>,
  );

const input = () => screen.getByTestId('personal-instructions-input') as HTMLTextAreaElement;
const save = () => screen.getByTestId('personal-instructions-save') as HTMLButtonElement;

describe('PersonalInstructionsSection', () => {
  it('uses the profile read the app already made, with no second request', async () => {
    useUserStore.setState({ profile: profile('Answer briefly.') });
    show();
    await waitFor(() => expect(input().value).toBe('Answer briefly.'));
    expect(api.getUser).not.toHaveBeenCalled();
    expect(input().disabled).toBe(false);
  });

  it('an account with none saved needs no request either', async () => {
    useUserStore.setState({ profile: profile(null) });
    show();
    await waitFor(() => expect(input().disabled).toBe(false));
    expect(input().value).toBe('');
    expect(api.getUser).not.toHaveBeenCalled();
  });

  it('asks once when the profile read did not give it, and a save updates the shared profile', async () => {
    useUserStore.setState({ profile: profile(undefined) });
    api.getUser.mockResolvedValue({ personalInstructions: 'From the account' });
    api.updatePersonalInstructions.mockResolvedValue('Changed');
    show();
    await waitFor(() => expect(input().value).toBe('From the account'));
    expect(api.getUser).toHaveBeenCalledTimes(1);
    fireEvent.change(input(), { target: { value: 'Changed' } });
    fireEvent.click(save());
    await waitFor(() => expect(screen.getByText(t.saved)).toBeTruthy());
    expect(useUserStore.getState().profile?.personalInstructions).toBe('Changed');
  });

  it('shows the saved text, saves a change and says so', async () => {
    api.getUser.mockResolvedValue({ personalInstructions: 'Answer briefly.' });
    api.updatePersonalInstructions.mockResolvedValue('Use bullet points.');
    show();
    await waitFor(() => expect(input().value).toBe('Answer briefly.'));
    expect(save().disabled).toBe(true);

    fireEvent.change(input(), { target: { value: 'Use bullet points.' } });
    expect(screen.getByText('18/1000')).toBeTruthy();
    fireEvent.click(save());

    await waitFor(() => expect(screen.getByText(t.saved)).toBeTruthy());
    expect(api.updatePersonalInstructions).toHaveBeenCalledWith('u1', 'Use bullet points.');
    expect(save().disabled).toBe(true);
  });

  it('keeps the box read-only while a save is on its way, so nothing typed meanwhile is lost', async () => {
    let finish: (value: string) => void = () => {};
    api.getUser.mockResolvedValue({});
    api.updatePersonalInstructions.mockImplementation(() => new Promise<string>((resolve) => { finish = resolve; }));
    show();
    await waitFor(() => expect(input().disabled).toBe(false));
    fireEvent.change(input(), { target: { value: 'Answer briefly.' } });
    fireEvent.click(save());
    await waitFor(() => expect(input().disabled).toBe(true));
    finish('Answer briefly.');
    await waitFor(() => expect(input().disabled).toBe(false));
    expect(input().value).toBe('Answer briefly.');
  });

  it('a read answering late does not replace what was typed (only the latest read counts)', async () => {
    let lateAnswer: (value: { personalInstructions: string }) => void = () => {};
    api.getUser
      .mockImplementationOnce(() => new Promise((resolve) => { lateAnswer = resolve; }))
      .mockResolvedValueOnce({ personalInstructions: 'Saved text' });
    // React's development mode runs the effect twice in one component: the second read is the one that counts.
    render(
      <React.StrictMode>
        <Theme>
          <PersonalInstructionsSection userId="u1" />
        </Theme>
      </React.StrictMode>,
    );
    await waitFor(() => expect(input().value).toBe('Saved text'));
    fireEvent.change(input(), { target: { value: 'Typed after loading' } });
    lateAnswer({ personalInstructions: 'Old answer' });
    await new Promise((r) => setTimeout(r, 20));
    expect(input().value).toBe('Typed after loading');
    expect(save().disabled).toBe(false);
  });

  it('keeps the typed text and says why when the save fails', async () => {
    api.getUser.mockResolvedValue({});
    api.updatePersonalInstructions.mockRejectedValue(new Error('down'));
    show();
    await waitFor(() => expect(input().disabled).toBe(false));
    fireEvent.change(input(), { target: { value: 'Answer briefly.' } });
    fireEvent.click(save());
    await waitFor(() => expect(screen.getByText(t.failed)).toBeTruthy());
    expect(input().value).toBe('Answer briefly.');
  });

  it('stays read-only with a retry when the account cannot be read', async () => {
    api.getUser.mockRejectedValueOnce(new Error('down')).mockResolvedValueOnce({ personalInstructions: 'Hi' });
    show();
    await waitFor(() => expect(screen.getByText(t.loadFailed)).toBeTruthy());
    expect(input().disabled).toBe(true);
    fireEvent.click(screen.getByText(en.action.tryAgain));
    await waitFor(() => expect(input().value).toBe('Hi'));
  });
});
