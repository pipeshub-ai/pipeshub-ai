import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import en from '@/lib/i18n/locales/en-US.json';
import '@/lib/i18n';

const api = vi.hoisted(() => ({ getUser: vi.fn(), updatePersonalInstructions: vi.fn() }));
vi.mock('../../api', () => ({ ProfileApi: api }));

import { PersonalInstructionsSection } from '../personal-instructions-section';

const t = en.workspace.profile.personalInstructions;

afterEach(cleanup);
beforeEach(() => {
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
