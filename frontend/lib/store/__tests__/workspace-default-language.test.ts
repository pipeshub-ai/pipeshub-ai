import { describe, it, expect, beforeEach, vi } from 'vitest';

vi.mock('@/lib/api/axios-instance', () => ({
  apiClient: { get: vi.fn() },
}));
const { changeLanguage } = vi.hoisted(() => ({ changeLanguage: vi.fn() }));
vi.mock('@/lib/i18n/config', () => ({ default: { changeLanguage } }));

import { apiClient } from '@/lib/api/axios-instance';
import { useLanguageStore } from '../language-store';
import { useFeatureFlagsStore, selectTemporaryChatEnabled } from '../feature-flags-store';

/** What an older build left in the browser, or nothing for a new visitor. */
function start(stored: { language: string; chosen?: boolean } | null) {
  useLanguageStore.setState({ language: 'en-US', chosen: undefined });
  if (stored) useLanguageStore.setState(stored as never);
  changeLanguage.mockClear();
}

const apply = (lang: string) => useLanguageStore.getState().applyWorkspaceDefault(lang);
const state = () => useLanguageStore.getState();

describe('the workspace default screen language', () => {
  beforeEach(() => localStorage.clear());

  it('is used by someone who never chose a language', async () => {
    start(null);
    apply('hi-IN');
    expect(state()).toMatchObject({ language: 'hi-IN', chosen: false });
    await vi.waitFor(() => expect(changeLanguage).toHaveBeenCalledWith('hi-IN'));
  });

  it('never replaces a language the person picked', () => {
    start(null);
    state().setLanguage('de-DE');
    changeLanguage.mockClear();
    apply('hi-IN');
    expect(state()).toMatchObject({ language: 'de-DE', chosen: true });
    expect(changeLanguage).not.toHaveBeenCalled();
  });

  it('keeps English when the person picked English themselves', () => {
    start(null);
    state().setLanguage('en-US');
    apply('hi-IN');
    expect(state().language).toBe('en-US');
  });

  it('keeps a non-English language an older build stored, which only the person could have picked', () => {
    start({ language: 'es-ES' });
    apply('hi-IN');
    expect(state().language).toBe('es-ES');
  });

  it('applies over English an older build stored, which may have been only the default', () => {
    start({ language: 'en-US' });
    apply('ko-KR');
    expect(state().language).toBe('ko-KR');
  });

  it('changes nothing when the workspace has no default', () => {
    start(null);
    apply('');
    expect(state()).toMatchObject({ language: 'en-US', chosen: undefined });
    expect(changeLanguage).not.toHaveBeenCalled();
  });

  it('follows the admin: a new default replaces the old one, and clearing it goes back to English', () => {
    start(null);
    apply('hi-IN');
    apply('zh-CN');
    expect(state().language).toBe('zh-CN');
    apply('');
    expect(state()).toMatchObject({ language: 'en-US', chosen: false });
  });

  it('ignores a value the app has no language for', () => {
    start(null);
    apply('ja-JP');
    expect(state().language).toBe('en-US');
  });

  it('a person who picks their own after following the default keeps it', () => {
    start(null);
    apply('hi-IN');
    state().setLanguage('en-IN');
    apply('zh-CN');
    expect(state()).toMatchObject({ language: 'en-IN', chosen: true });
  });
});

describe('loading the flags', () => {
  beforeEach(() => {
    localStorage.clear();
    useFeatureFlagsStore.setState({ flags: null });
    vi.mocked(apiClient.get).mockReset();
  });

  it('applies the default language the server sends with them', async () => {
    start(null);
    vi.mocked(apiClient.get).mockResolvedValue({ data: { featureFlags: {}, defaultLanguage: 'de-DE' } } as never);
    await useFeatureFlagsStore.getState().fetchFlags();
    expect(state().language).toBe('de-DE');
  });

  it('changes nothing when an older server sends none', async () => {
    start(null);
    vi.mocked(apiClient.get).mockResolvedValue({ data: { featureFlags: {} } } as never);
    await useFeatureFlagsStore.getState().fetchFlags();
    expect(state().language).toBe('en-US');
  });
});

describe('selectTemporaryChatEnabled', () => {
  const read = (flags: Record<string, boolean> | null) => selectTemporaryChatEnabled({ flags } as never);

  it('is on until the flags load, when the flag is absent, and when it is on', () => {
    expect(read(null)).toBe(true);
    expect(read({})).toBe(true);
    expect(read({ ENABLE_TEMPORARY_CHAT: true })).toBe(true);
  });

  it('is off only when an admin turned it off', () => {
    expect(read({ ENABLE_TEMPORARY_CHAT: false })).toBe(false);
  });
});
