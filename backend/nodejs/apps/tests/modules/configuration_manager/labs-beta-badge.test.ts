/**
 * Labs draws the yellow Beta badge from a flag's `beta` field. A "(Beta)" written into the label shows as plain
 * text beside the badges of the other beta flags, so a beta flag says so through the field alone.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { PLATFORM_FEATURE_FLAGS } from '../../../src/modules/configuration_manager/constants/constants';

describe('Labs Beta badge', () => {
  it('no flag label carries "(Beta)"; the badge says it', () => {
    for (const flag of PLATFORM_FEATURE_FLAGS) {
      expect(flag.label, flag.key).to.not.match(/\(beta\)/i);
    }
  });

  it('marks compare models and the prompt library as beta, and not skills', () => {
    for (const key of ['ENABLE_CHAT_COMPARE', 'ENABLE_PROMPT_LIBRARY']) {
      expect(PLATFORM_FEATURE_FLAGS.find((flag) => flag.key === key)?.beta, key).to.equal(true);
    }
    expect(PLATFORM_FEATURE_FLAGS.find((flag) => flag.key === 'ENABLE_SKILLS')?.beta).to.not.equal(true);
  });
});
