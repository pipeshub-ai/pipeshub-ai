/**
 * An answer that could not be built from the records the person chose says so: the server journals a run notice
 * (`chosen_records_unavailable`), shown live (the projector's `notice` frame) and after a reload (the saved `notice`
 * part), in every locale, and never twice.
 */
import React from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { I18nextProvider } from 'react-i18next';
import '@/lib/__tests__/test-i18n';
import { createInstance } from 'i18next';
import { locales } from '@/lib/i18n/locales';
import { createAGUIEventHandler } from '../../../agui-event-handler';
import type { MessagePart } from '../../../types';
import { RunNotices } from '../agent-activity';

const LOCALES = ['en-US', 'en-IN', 'de-DE', 'es-ES', 'hi-IN', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW', 'cs-CZ'];
const NOTICE: MessagePart = { type: 'notice', code: 'chosen_records_unavailable', runId: 'run-1' };
// Every locale's own words, to compare each rendered notice with.
const multilingual = createInstance();
void multilingual.init({
  lng: 'en-US',
  fallbackLng: false,
  resources: Object.fromEntries(Object.entries(locales).map(([lng, translation]) => [lng, { translation }])),
  initAsync: false,
});
const notes = () => screen.queryAllByRole('note').map((note) => note.textContent);

afterEach(() => cleanup());

describe('the answer says when an earlier choice of records could not be loaded', () => {
  it('shows the notice once, in plain words', () => {
    render(<Theme><RunNotices parts={[NOTICE, NOTICE]} /></Theme>);
    expect(notes()).toEqual(['An earlier choice could not be loaded for this answer.']);
  });

  it('shows nothing when the run carried no such notice', () => {
    render(<Theme><RunNotices parts={[{ type: 'notice', code: 'resumed', runId: 'run-1' }]} /></Theme>);
    expect(notes()).not.toContain('An earlier choice could not be loaded for this answer.');
  });

  it('live: the notice frame builds the part a reload shows', () => {
    let parts: MessagePart[] = [];
    const handle = createAGUIEventHandler({ onParts: (next) => (parts = [...next]) });
    handle({ id: 'a', event: 'CUSTOM', data: { type: 'CUSTOM', name: 'notice', value: { code: 'chosen_records_unavailable' }, runId: 'run-1' } });
    expect(parts.filter((part) => part.type === 'notice')).toEqual([NOTICE]);
  });

  it('every locale words it (no key shows through)', async () => {
    for (const locale of LOCALES) {
      await multilingual.changeLanguage(locale);
      render(<I18nextProvider i18n={multilingual}><Theme><RunNotices parts={[NOTICE]} /></Theme></I18nextProvider>);
      const [text, ...rest] = notes();
      expect(rest, locale).toHaveLength(0);
      const words = multilingual.getFixedT(locale)('agentActivity.notice.chosenRecordsUnavailable');
      expect(words, locale).not.toMatch(/agentActivity\./);
      expect(text, locale).toBe(words);
      cleanup();
    }
  });
});
