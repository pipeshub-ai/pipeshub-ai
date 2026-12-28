import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import { EXTRA_FEATURE_FLAG_SAFE_VALUES } from '../../../src/edition';
import { featureFlagSafeValues, flagSafeValue } from '../../../src/libs/secrets/secretKeys';

/** Flag safe values: the shared registry's featureFlags plus the flags this build's edition seam defines. */
describe('feature flag safe values', () => {
  const file = path.resolve(__dirname, '../../../../../config/secret_key_registry.json');
  const shared: Record<string, { safe: boolean | 'refuse' }> = JSON.parse(fs.readFileSync(file, 'utf8')).featureFlags;

  it('answers every shared flag with its registry safe value, case-insensitively', () => {
    for (const [flag, entry] of Object.entries(shared)) {
      expect(flagSafeValue(flag), flag).to.equal(entry.safe);
      expect(flagSafeValue(flag.toLowerCase()), flag).to.equal(entry.safe);
    }
  });

  it('adds the edition flags, none of which repeats a shared one', () => {
    for (const flag of Object.keys(EXTRA_FEATURE_FLAG_SAFE_VALUES))
      expect(Object.prototype.hasOwnProperty.call(shared, flag), flag).to.equal(false);
    expect(featureFlagSafeValues()).to.deep.equal({ ...shared, ...EXTRA_FEATURE_FLAG_SAFE_VALUES });
  });

  it('refuses a flag no table lists (fail closed)', () => {
    expect(flagSafeValue('ENABLE_NOT_LISTED_ANYWHERE')).to.equal('refuse');
  });
});
