/** The checked-in contract drives the Advanced drawer: every setting it lists must parse and have words. */
import { describe, expect, it } from 'vitest';
import i18n from '@/lib/__tests__/test-i18n';
import { AI_MODE_OVERRIDE_SPECS, overrideAppliesTo, overridesForMode } from '../ai-mode-contract';
import { aiModeSettingLabel } from '../ai-mode-i18n';

describe('AI mode contract in the dashboard', () => {
  it('parses every override with a known type and liveness', () => {
    expect(AI_MODE_OVERRIDE_SPECS.length).toBeGreaterThan(0);
    for (const spec of AI_MODE_OVERRIDE_SPECS) {
      expect(spec.type, spec.key).not.toBe('unavailable');
      expect(spec.liveness, spec.key).not.toBe('unavailable');
    }
  });

  it('has a label for every override, not its raw key', () => {
    const t = i18n.getFixedT('en-US');
    for (const spec of AI_MODE_OVERRIDE_SPECS) {
      expect(aiModeSettingLabel(t, spec.key).rawId, spec.key).toBeNull();
    }
  });

  it('keeps private-only settings off the cloud mode', () => {
    const privateOnly = AI_MODE_OVERRIDE_SPECS.filter((spec) => spec.modes === 'private');
    expect(privateOnly.length).toBeGreaterThan(0);
    for (const spec of privateOnly) expect(overrideAppliesTo(spec, 'cloud'), spec.key).toBe(false);
    expect(
      overridesForMode(AI_MODE_OVERRIDE_SPECS, 'cloud', { agentChatMode: 'quick', webSearch: true, 'indexing.classify': false }),
    ).toEqual({ 'indexing.classify': false });
  });
});
