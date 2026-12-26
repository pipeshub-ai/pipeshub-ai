import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import { renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import testI18n from '@/lib/__tests__/test-i18n';
import itIT from '@/lib/i18n/locales/it-IT.json';
import { SettingsSaveBar } from '../settings-save-bar';

afterEach(cleanup);

describe('SettingsSaveBar', () => {
  it('takes its buttons out of the tab order while hidden', () => {
    renderInTheme(<SettingsSaveBar visible={false} onDiscard={vi.fn()} onSave={vi.fn()} />);

    expect(screen.getByRole('button', { name: 'Save' }).closest('[inert]')).not.toBeNull();
  });

  it('is reachable when shown', () => {
    renderInTheme(<SettingsSaveBar visible onDiscard={vi.fn()} onSave={vi.fn()} />);

    expect(screen.getByRole('button', { name: 'Save' }).closest('[inert]')).toBeNull();
  });

  it('labels its buttons in the language the user picked', async () => {
    testI18n.addResourceBundle('it-IT', 'translation', itIT, true, true);
    await testI18n.changeLanguage('it-IT');
    try {
      renderInTheme(<SettingsSaveBar visible onDiscard={vi.fn()} onSave={vi.fn()} />);

      expect(screen.getByRole('button', { name: 'Scarta modifiche' })).toBeDefined();
      expect(screen.getByRole('button', { name: 'Salva' })).toBeDefined();
    } finally {
      await testI18n.changeLanguage('en-US');
    }
  });
});
