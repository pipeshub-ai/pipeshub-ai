import 'reflect-metadata';
import { expect } from 'chai';
import crypto from 'crypto';
import sinon from 'sinon';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import { SecretUnavailable } from '../../../src/libs/errors/encryption.errors';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';

/**
 * a stored secret that cannot be decrypted is an error, never an absent value, and the HTTP
 * answer is 503 CONFIG_UNREADABLE with nothing about the value in it.
 */
const key = (seed: string) => crypto.createHash('sha256').update(seed).digest('hex');

describe('SecretUnavailable', () => {
  const right = EncryptionService.getInstance('aes-256-gcm', key('right'));
  const wrongCipher = new (EncryptionService as any)('aes-256-gcm', key('wrong')) as EncryptionService;

  const decryptError = (stored: string | null | undefined): unknown => {
    try {
      right.decrypt(stored);
    } catch (error) {
      return error;
    }
    return undefined;
  };

  it('is raised for a value written under another key (tag failure)', () => {
    const error = decryptError(wrongCipher.encrypt('{"clientSecret":"s3cret"}'));
    expect(error).to.be.instanceOf(SecretUnavailable);
    expect((error as SecretUnavailable).reason).to.equal('tag_failure');
  });

  for (const [name, stored] of Object.entries({
    garbage: 'this is not a ciphertext',
    'bad hex': 'zz:yy:xx',
    'four parts': 'aa:bb:cc:dd',
    'two parts': 'aa:bb',
  })) {
    it(`is raised for an unknown format (${name})`, () => {
      const error = decryptError(stored);
      expect(error).to.be.instanceOf(SecretUnavailable);
      expect((error as SecretUnavailable).reason).to.equal('unknown_format');
    });
  }

  it('is not raised for an absent value: null stays a different error, and a readable value reads', () => {
    expect(decryptError(null)).to.not.be.instanceOf(SecretUnavailable);
    expect(right.decrypt(right.encrypt('hello'))).to.equal('hello');
  });

  it('carries no ciphertext or plaintext', () => {
    const ciphertext = wrongCipher.encrypt('super-secret-plaintext');
    const error = decryptError(ciphertext) as SecretUnavailable;
    const text = JSON.stringify(error.toJSON()) + error.message;
    expect(text).to.not.include('super-secret-plaintext');
    expect(text).to.not.include(ciphertext.split(':')[1]);
  });

  it('is answered as 503 CONFIG_UNREADABLE, in its own words', () => {
    const res: any = {
      status: sinon.stub(),
      json: sinon.stub(),
      setHeader: sinon.stub(),
      headersSent: false,
    };
    res.status.returns(res);
    res.json.returns(res);
    const logger = { error: sinon.stub(), warn: sinon.stub(), info: sinon.stub(), debug: sinon.stub() };
    const original = (ErrorMiddleware as any).logger;
    (ErrorMiddleware as any).logger = logger;
    try {
      const req: any = { headers: {}, body: {}, params: {}, query: {}, path: '/x', method: 'GET', ip: '::1', get: sinon.stub() };
      ErrorMiddleware.handleError()(new SecretUnavailable('tag_failure'), req, res, sinon.stub() as never);
    } finally {
      (ErrorMiddleware as any).logger = original;
    }
    expect(res.status.firstCall.args[0]).to.equal(503);
    const body = res.json.firstCall.args[0];
    expect(body.error.code).to.equal('CONFIG_UNREADABLE');
    expect(body.error.message).to.include('cannot be read');
  });

  it('a CAS failure reaches the caller as an error, not as a conflict', async () => {
    const service = KeyValueStoreService.getInstance({ storeType: 'redis' } as any);
    (service as any).isInitialized = true;
    (service as any).store = {
      compareAndSet: sinon.stub().rejects(new Error('backend down')),
      getKey: sinon.stub().resolves(null), // the key fence read: none recorded yet
      publishCacheInvalidation: sinon.stub().resolves(),
    };
    let outcome: unknown;
    try {
      outcome = await service.compareAndSet('k', null, 'v');
    } catch (error) {
      outcome = error;
    }
    expect(outcome).to.be.instanceOf(Error);
    expect((outcome as Error).message).to.equal('backend down');
  });
});
