import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as cmConfig from '../../../../src/modules/configuration_manager/config/config';
import * as encryptorModule from '../../../../src/libs/encryptor/encryptor';
import { SecretUnavailable } from '../../../../src/libs/errors/encryption.errors';
import {
  setAtlassianCredentials,
  setOneDriveCredentials,
  setSharePointCredentials,
} from '../../../../src/modules/configuration_manager/controller/cm_controller';

// Atlassian, OneDrive and SharePoint credential saves go through the update primitive: a stored value that cannot be
// read (a wrong SECRET_KEY) is never overwritten by a save of the form, and the save answers 503.
const LOST = 'ab:cd:ef';
const FORM = { clientId: 'new-client', clientSecret: 'new-secret', tenantId: 'new-tenant' };

describe('Atlassian, OneDrive and SharePoint credential saves over an unreadable stored value', () => {
  beforeEach(() => {
    sinon.stub(cmConfig, 'loadConfigurationManagerConfig').returns({ algorithm: 'aes', secretKey: 'k' } as any);
    sinon.stub(encryptorModule.EncryptionService, 'getInstance').returns({
      encrypt: (v: string) => `aa:bb:${Buffer.from(v).toString('hex')}`,
      decrypt: () => {
        throw new SecretUnavailable('tag_failure');
      },
    } as any);
  });
  afterEach(() => sinon.restore());

  for (const [name, save] of [
    ['Atlassian', setAtlassianCredentials],
    ['OneDrive', setOneDriveCredentials],
    ['SharePoint', setSharePointCredentials],
  ] as const) {
    it(`${name}: answers 503 and writes nothing`, async () => {
      const kv: any = {
        get: sinon.stub().resolves(LOST),
        set: sinon.stub().resolves(),
        compareAndSet: sinon.stub().resolves(true),
      };
      const next = sinon.stub();
      const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub().returnsThis(), end: sinon.stub() };
      await (save as any)(kv)({ query: {}, body: { ...FORM }, params: {}, user: { userId: 'u1', orgId: 'o1' } }, res, next);
      expect(next.firstCall?.args[0]).to.be.instanceOf(SecretUnavailable);
      expect(kv.compareAndSet.called).to.equal(false);
      expect(kv.set.called).to.equal(false);
      expect(res.json.called).to.equal(false);
    });
  }
});
