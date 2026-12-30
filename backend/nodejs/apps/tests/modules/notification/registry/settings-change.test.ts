import { expect } from 'chai';
import sinon from 'sinon';
import { EncryptionService } from '../../../../src/libs/encryptor/encryptor';
import * as configLoader from '../../../../src/modules/configuration_manager/config/config';
import {
  signInStepsDiffer,
  watchSetting,
} from '../../../../src/modules/notification/registry/settings-change';

describe('settings change detection', () => {
  const secretKey = 'a'.repeat(64);
  const algorithm = 'aes-256-gcm';
  const encryption = () => EncryptionService.getInstance(algorithm, secretKey);
  let stored: string | null;
  const kv = { get: async () => stored } as any;
  const sealed = (value: unknown) =>
    encryption().encrypt(JSON.stringify(value));

  beforeEach(() => {
    stored = null;
    sinon
      .stub(configLoader, 'loadConfigurationManagerConfig')
      .returns({ algorithm, secretKey } as any);
  });
  afterEach(() => sinon.restore());

  const changedBy = async (before: string | null, after: string | null) => {
    stored = before;
    const changed = await watchSetting(kv, '/x');
    stored = after;
    return changed();
  };

  it('ignores a re-encryption of the same value, nested or not', async () => {
    expect(
      await changedBy(
        sealed({ host: 'h', port: 25 }),
        sealed({ port: 25, host: 'h' }),
      ),
    ).to.equal(false);
    const nested = () =>
      JSON.stringify({ storageType: 's3', s3: sealed({ bucketName: 'b' }) });
    expect(await changedBy(nested(), nested())).to.equal(false);
  });

  it('compares a value that only looks like JSON as plain text', async () => {
    const smtp = (password: string) => sealed({ host: 'h', password });
    expect(await changedBy(smtp('{secret'), smtp('{secret'))).to.equal(false);
    expect(await changedBy(smtp('[one'), smtp('[two'))).to.equal(true);
  });

  it('ignores a new write time', async () => {
    expect(
      await changedBy(
        sealed({ a: 1, updatedAt: 'x' }),
        sealed({ a: 1, updatedAt: 'y' }),
      ),
    ).to.equal(false);
  });

  it('reports a new, removed or different value', async () => {
    expect(
      await changedBy(sealed({ host: 'h' }), sealed({ host: 'i' })),
    ).to.equal(true);
    expect(await changedBy(null, sealed({ host: 'h' }))).to.equal(true);
    expect(await changedBy(sealed({ host: 'h' }), null)).to.equal(true);
  });

  it('counts an unreadable setting as changed', async () => {
    expect(await changedBy('{not json', '{not json')).to.equal(true);
  });

  it('compares sign-in steps by order and method types only', () => {
    const one = [
      { order: 1, allowedMethods: [{ type: 'password' }, { type: 'google' }] },
    ];
    const same = [
      {
        order: 1,
        allowedMethods: [{ type: 'google', _id: 'z' }, { type: 'password' }],
      },
    ];
    expect(signInStepsDiffer(one, same)).to.equal(false);
    expect(
      signInStepsDiffer(one, [
        { order: 1, allowedMethods: [{ type: 'password' }] },
      ]),
    ).to.equal(true);
    expect(signInStepsDiffer(undefined, one)).to.equal(true);
  });
});
