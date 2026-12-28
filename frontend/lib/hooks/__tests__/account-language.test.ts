import { describe, it, expect, beforeEach, vi } from 'vitest';

const { updateLanguage, changeLanguage } = vi.hoisted(() => ({
  updateLanguage: vi.fn(),
  changeLanguage: vi.fn(),
}));
vi.mock('@/app/(main)/workspace/profile/api', () => ({ ProfileApi: { updateLanguage } }));
vi.mock('@/lib/i18n/config', () => ({ default: { changeLanguage } }));

import { followAccountLanguage } from '../account-language';
import { useLanguageStore, type Language } from '@/lib/store/language-store';

const language = () => useLanguageStore.getState().language;
const pick = (lang: Language) => useLanguageStore.getState().setLanguage(lang);

describe('the screen language saved on the account', () => {
  beforeEach(() => {
    localStorage.clear();
    useLanguageStore.setState({ language: 'en-US' });
    updateLanguage.mockReset().mockResolvedValue(undefined);
  });

  it("shows the account's language on a browser that keeps another, and saves nothing", () => {
    const stop = followAccountLanguage('u1', 'hi-IN');
    expect(language()).toBe('hi-IN');
    expect(updateLanguage).not.toHaveBeenCalled();
    stop();
  });

  it('copies a language this browser kept into an account that has none, once', () => {
    useLanguageStore.setState({ language: 'de-DE' });
    const stop = followAccountLanguage('u1', null);
    expect(language()).toBe('de-DE');
    expect(updateLanguage).toHaveBeenCalledTimes(1);
    expect(updateLanguage).toHaveBeenCalledWith('u1', 'de-DE');
    stop();
  });

  it("saves nothing for an account with none while the browser is still on the app's default", () => {
    const stop = followAccountLanguage('u1', null);
    expect(language()).toBe('en-US');
    expect(updateLanguage).not.toHaveBeenCalled();
    stop();
  });

  it('ignores a value the app has no language for, as if none were saved', () => {
    const stop = followAccountLanguage('u1', 'ja-JP');
    expect(language()).toBe('en-US');
    expect(updateLanguage).not.toHaveBeenCalled();
    stop();
  });

  it('saves each language the person picks afterwards, and not the one the account already holds', () => {
    const stop = followAccountLanguage('u1', 'hi-IN');
    pick('ko-KR');
    expect(updateLanguage).toHaveBeenLastCalledWith('u1', 'ko-KR');
    pick('ko-KR');
    expect(updateLanguage).toHaveBeenCalledTimes(1);
    stop();
  });

  it('keeps a picked language in the browser when saving fails, and tries again on the next pick of it', async () => {
    updateLanguage.mockRejectedValueOnce(new Error('offline'));
    const stop = followAccountLanguage('u1', null);
    pick('es-ES');
    await vi.waitFor(() => expect(updateLanguage).toHaveBeenCalledTimes(1));
    await Promise.resolve();
    expect(language()).toBe('es-ES');
    pick('en-US');
    pick('es-ES');
    // Sent after the pick before it has finished: saves go one at a time.
    await vi.waitFor(() => expect(updateLanguage).toHaveBeenLastCalledWith('u1', 'es-ES'));
    stop();
  });

  it('stops saving once signed out (the cleanup ran)', () => {
    const stop = followAccountLanguage('u1', 'hi-IN');
    stop();
    pick('zh-CN');
    expect(updateLanguage).not.toHaveBeenCalled();
  });
});

describe('the screen language saved on the account: order', () => {
  it('sends a newer pick only after the older save has finished', async () => {
    let finishFirst: () => void = () => {};
    updateLanguage
      .mockReset()
      .mockImplementationOnce(() => new Promise<void>((resolve) => { finishFirst = resolve; }))
      .mockResolvedValue(undefined);
    useLanguageStore.setState({ language: 'en-US' });
    const stop = followAccountLanguage('u1', 'en-US');
    pick('de-DE');
    pick('hi-IN');
    expect(updateLanguage.mock.calls).toEqual([['u1', 'de-DE']]);
    finishFirst();
    await vi.waitFor(() => expect(updateLanguage.mock.calls).toEqual([['u1', 'de-DE'], ['u1', 'hi-IN']]));
    stop();
  });
});
