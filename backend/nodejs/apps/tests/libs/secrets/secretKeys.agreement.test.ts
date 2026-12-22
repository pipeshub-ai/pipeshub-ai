import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';
import {
  COMPONENT_SEALED_KEYS,
  LEGACY_PLAINTEXT_KEYS,
  classify,
  RECOVERY_DELETABLE_KEYS,
  RECOVERY_SECRET_FIELDS,
  UNENCRYPTED_KEYS,
  UNENCRYPTED_PREFIXES,
  isSecretBearing,
} from '../../../src/libs/secrets/secretKeys';

/** The Node registry equals backend/config/secret_key_registry.json, which the Python registry is checked against too. */
describe('secret key registry', () => {
  const file = path.resolve(__dirname, '../../../../../config/secret_key_registry.json');
  const data = JSON.parse(fs.readFileSync(file, 'utf8'));

  it('has the same lists as the shared registry (and so as Python)', () => {
    expect([...UNENCRYPTED_KEYS].sort()).to.deep.equal([...data.unencryptedKeys].sort());
    expect([...UNENCRYPTED_PREFIXES].sort()).to.deep.equal([...data.unencryptedPrefixes].sort());
    expect([...LEGACY_PLAINTEXT_KEYS].sort()).to.deep.equal([...data.legacyPlaintextKeys].sort());
    expect([...COMPONENT_SEALED_KEYS].sort()).to.deep.equal([...data.componentSealedKeys].sort());
    expect(RECOVERY_SECRET_FIELDS).to.deep.equal(data.recoverySecretFields);
    expect([...RECOVERY_DELETABLE_KEYS]).to.deep.equal(data.recoveryDeletableKeys);
  });

  it('calls every key outside the plaintext list secret-bearing, scoped or not', () => {
    for (const key of ['/services/smtp', '/services/aiModels', '/services/metricsCollection', 'org1/services/smtp']) {
      expect(isSecretBearing(key), key).to.equal(true);
    }
    for (const key of ['/services/endpoints', '/services/storage', 'org1/services/storage', '/services/platform/artifactRollout/membership/m1']) {
      expect(isSecretBearing(key), key).to.equal(false);
    }
  });

  it('classifies the documents Node seals for a component as component-sealed, never a SECRET_KEY secret', () => {
    const paths = [
      configPaths.agentHarness.componentEgressProxy,
      configPaths.agentHarness.componentSandboxBroker,
    ];
    expect([...COMPONENT_SEALED_KEYS].sort()).to.deep.equal([...paths].sort());
    for (const p of paths) {
      expect(classify(p), p).to.equal('component-sealed');
      expect(classify(`org1${p}`), p).to.equal('component-sealed');
      expect(isSecretBearing(p), p).to.equal(true); // the stores still encrypt it
    }
    expect(classify('/services/chatPanel/org1/users/u1/introSeen')).to.equal('plain');
  });
});
