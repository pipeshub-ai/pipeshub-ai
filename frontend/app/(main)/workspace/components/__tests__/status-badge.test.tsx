import React from 'react';
import { describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import { renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import testI18n from '@/lib/__tests__/test-i18n';
import itIT from '@/lib/i18n/locales/it-IT.json';
import { StatusBadge } from '../status-badge';

describe('StatusBadge', () => {
  it('names the status in the language the user picked', async () => {
    testI18n.addResourceBundle('it-IT', 'translation', itIT, true, true);
    await testI18n.changeLanguage('it-IT');
    try {
      renderInTheme(<StatusBadge status="Active" />);

      expect(screen.getByText('Attivo')).toBeDefined();
    } finally {
      await testI18n.changeLanguage('en-US');
    }
  });
});
