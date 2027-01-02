import { createInstance } from 'i18next';
import { describe, expect, it } from 'vitest';
import de from '@/lib/i18n/locales/de-DE.json';
import { workspaceHint } from '../workspace-hint';

describe('workspaceHint in German', () => {
  it('does not say Konnektor twice for a connector named one', async () => {
    const i18n = createInstance();
    await i18n.init({ lng: 'de-DE', resources: { 'de-DE': { translation: de } } });

    const line = workspaceHint(i18n.t, {
      workspaceName: null,
      source: 'Notion',
      name: 'Notion-Konnektor',
    });

    expect(line).toContain('Notion-Konnektor');
    expect(line?.match(/Konnektor/g)).toHaveLength(1);
    expect(line).not.toContain('Connector');
  });
});
