import { expect } from 'chai';
import sinon from 'sinon';
import { Logger } from '../../../src/libs/services/logger.service';
import {
  allowReplaceUnreadable,
  currentReplaceGrant,
  runWithReplaceGrant,
  type ReplaceUnreadableGrant,
} from '../../../src/libs/secrets/replaceUnreadable';
import {
  readConfig,
  replaceConfig,
  updateConfig,
  type Cipher,
} from '../../../src/libs/secrets/updateConfig';
import { isSecretBearing } from '../../../src/libs/secrets/secretKeys';
import { ConfigConflict, SecretUnavailable } from '../../../src/libs/errors/encryption.errors';

class Kv {
  values = new Map<string, string>();
  async get<T>(key: string): Promise<T | null> {
    return (this.values.get(key) ?? null) as T | null;
  }
  async compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean> {
    if ((this.values.get(key) ?? null) !== expected) return false;
    this.values.set(key, next as unknown as string);
    return true;
  }
}

// Ciphertext written under another SECRET_KEY does not decrypt.
const cipher: Cipher = {
  encrypt: (t) => `aa:bb:${Buffer.from(t).toString('hex')}`,
  decrypt: (t) => {
    const m = /^aa:bb:([0-9a-f]+)$/.exec(t);
    if (!m) throw new SecretUnavailable('tag_failure');
    return Buffer.from(m[1]!, 'hex').toString();
  },
};

const KEY = '/services/smtp';
const LOST = 'ab:cd:ef'; // written under the lost key
const FRESH = { host: 'new.example', port: 587, fromEmail: 'new@example.com', username: 'u', password: 'fresh-pw' };
const GRANT: ReplaceUnreadableGrant = { orgId: 'org1', userId: 'admin1', reason: 'explicit replace of an unreadable stored value' };

const lostKv = (): Kv => {
  const kv = new Kv();
  kv.values.set(KEY, LOST);
  return kv;
};
const outcome = async (p: Promise<unknown>): Promise<unknown> => {
  try {
    await p;
    return undefined;
  } catch (e) {
    return e;
  }
};

describe('explicit replace of an unreadable stored value', () => {
  let warn: sinon.SinonStub;
  beforeEach(() => {
    warn = sinon.stub(Logger.prototype, 'warn');
  });
  afterEach(() => sinon.restore());

  it('an accidental save (no grant) is refused and changes nothing', async () => {
    const kv = lostKv();
    expect(await outcome(replaceConfig(kv, cipher, KEY, FRESH))).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get(KEY)).to.equal(LOST);
  });

  it('a full replace by a granted admin session succeeds and emits one audit event without the value', async () => {
    const kv = lostKv();
    await runWithReplaceGrant(GRANT, () => replaceConfig(kv, cipher, KEY, FRESH));
    expect((await readConfig(kv, cipher, KEY)).value).to.deep.equal(FRESH);
    const audits = warn.getCalls().filter((c) => (c.args[1] as { audit?: boolean } | undefined)?.audit === true);
    expect(audits).to.have.length(1);
    expect(audits[0]!.args[1]).to.deep.include({ configKey: KEY, orgId: 'org1', userId: 'admin1' });
    expect(JSON.stringify(warn.args)).to.not.contain('fresh-pw').and.not.contain('new.example');
  });

  it('a partial replace is refused: masked placeholder, missing or empty secret field', async () => {
    for (const partial of [
      { ...FRESH, password: '*'.repeat(16) },
      { ...FRESH, host: '•'.repeat(8) },
      { port: 587, fromEmail: 'a@b.c' },
      { ...FRESH, fromEmail: '' },
    ]) {
      const kv = lostKv();
      const err = await runWithReplaceGrant(GRANT, () => outcome(replaceConfig(kv, cipher, KEY, partial)));
      expect(err, JSON.stringify(Object.keys(partial))).to.be.instanceOf(SecretUnavailable);
      expect(kv.values.get(KEY)).to.equal(LOST);
    }
  });

  it('a key that lists no secret fields is never replaced this way', async () => {
    const kv = new Kv();
    kv.values.set('/services/unlistedSecret', LOST);
    const err = await runWithReplaceGrant(GRANT, () =>
      outcome(updateConfig(kv, cipher, '/services/unlistedSecret', () => ({ llm: [] }))),
    );
    expect(err).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get('/services/unlistedSecret')).to.equal(LOST);
  });

  it('a concurrent change is a 409 conflict, not a retry into an overwrite', async () => {
    const kv = lostKv();
    const err = await runWithReplaceGrant(GRANT, () =>
      outcome(
        updateConfig(kv, cipher, KEY, () => {
          kv.values.set(KEY, cipher.encrypt(JSON.stringify({ host: 'other.example', fromEmail: 'x@y.z' })));
          return FRESH;
        }),
      ),
    );
    expect(err).to.be.instanceOf(ConfigConflict);
    expect((await readConfig<{ host: string }>(kv, cipher, KEY)).value?.host).to.equal('other.example');
  });

  it('never swaps against a value saved after the failed read: the bytes it checks must be unreadable themselves', async () => {
    const kv = lostKv();
    const saved = cipher.encrypt(JSON.stringify({ host: 'saved.example', fromEmail: 'x@y.z' }));
    const realGet = kv.get.bind(kv);
    let reads = 0;
    kv.get = async <T>(key: string): Promise<T | null> => {
      const value = await realGet<T>(key);
      reads++;
      if (reads === 1) kv.values.set(KEY, saved); // the right-key save lands right after the failed read
      return value;
    };
    const err = await runWithReplaceGrant(GRANT, () => outcome(updateConfig(kv, cipher, KEY, () => FRESH)));
    expect(err).to.be.instanceOf(ConfigConflict);
    expect(kv.values.get(KEY)).to.equal(saved);
  });

  it('never swaps against a value a process holding the other key saved after the failed read', async () => {
    const kv = lostKv();
    const savedUnderTheOldKey = 'cd:ef:01'; // also unreadable to this process, but not the bytes that failed
    const realGet = kv.get.bind(kv);
    let reads = 0;
    kv.get = async <T>(key: string): Promise<T | null> => {
      const value = await realGet<T>(key);
      reads++;
      if (reads === 1) kv.values.set(KEY, savedUnderTheOldKey);
      return value;
    };
    const err = await runWithReplaceGrant(GRANT, () => outcome(updateConfig(kv, cipher, KEY, () => FRESH)));
    expect(err).to.be.instanceOf(ConfigConflict);
    expect(kv.values.get(KEY)).to.equal(savedUnderTheOldKey);
  });

  it("never replaces another organisation's key under this organisation's grant", async () => {
    const kv = new Kv();
    kv.values.set('org2/services/smtp', LOST);
    const err = await runWithReplaceGrant(GRANT, () =>
      outcome(updateConfig(kv, cipher, 'org2/services/smtp', () => FRESH)),
    );
    expect(err).to.be.instanceOf(SecretUnavailable);
    expect(kv.values.get('org2/services/smtp')).to.equal(LOST);
    kv.values.set('org1/services/smtp', LOST);
    await runWithReplaceGrant(GRANT, () => updateConfig(kv, cipher, 'org1/services/smtp', () => FRESH));
    expect(kv.values.get('org1/services/smtp')).to.not.equal(LOST);
  });

  describe('who gets a grant (middleware)', () => {
    const run = async (req: Record<string, unknown>, isAdmin = async () => true) => {
      let seen: ReplaceUnreadableGrant | undefined = undefined;
      let called = 0;
      await allowReplaceUnreadable(isAdmin)(req as never, {} as never, () => {
        called++;
        seen = currentReplaceGrant();
      });
      return { seen: seen as ReplaceUnreadableGrant | undefined, called };
    };
    const session = { userId: 'admin1', orgId: 'org1' };

    it('grants an admin session that sent the flag, and removes the flag from the body', async () => {
      const req = { user: session, body: { host: 'h', replaceUnreadable: true } };
      const { seen, called } = await run(req);
      expect(called).to.equal(1);
      expect(seen).to.deep.include({ orgId: 'org1', userId: 'admin1' });
      expect(req.body).to.deep.equal({ host: 'h' }); // never stored
    });

    it('does not grant without the flag, or when the flag is not the boolean true', async () => {
      for (const flag of [undefined, 'true', 1, false]) {
        const { seen, called } = await run({ user: session, body: { replaceUnreadable: flag } });
        expect(called).to.equal(1);
        expect(seen).to.equal(undefined);
      }
    });

    it('does not grant an OAuth app token or a personal access token (isOAuth)', async () => {
      const { seen } = await run({ user: { ...session, isOAuth: true }, body: { replaceUnreadable: true } });
      expect(seen).to.equal(undefined);
    });

    it('does not grant a service token', async () => {
      const { seen } = await run({ user: session, tokenPayload: { scopes: ['x'] }, body: { replaceUnreadable: true } });
      expect(seen).to.equal(undefined);
    });

    it('does not grant a non-admin, an unknown caller, or when the admin check fails', async () => {
      const body = { replaceUnreadable: true };
      expect((await run({ user: session, body }, async () => false)).seen).to.equal(undefined);
      expect((await run({ body })).seen).to.equal(undefined);
      expect((await run({ user: { userId: 'u' }, body })).seen).to.equal(undefined);
      const failing = async (): Promise<boolean> => {
        throw new Error('db down');
      };
      expect((await run({ user: session, body }, failing)).seen).to.equal(undefined);
    });
  });
});

describe('/migrations/ flags are not secrets', () => {
  it('are not secret-bearing, so they are stored and read as plain JSON and never raise SecretUnavailable for a wrong key', async () => {
    expect(isSecretBearing('/migrations/kb_apps_v1')).to.equal(false);
    expect(isSecretBearing('/migrations/legacy_plaintext_secret_reencrypt_v1')).to.equal(false);
    const kv = new Kv();
    kv.values.set('/migrations/kb_apps_v1', JSON.stringify(JSON.stringify({ done: true })));
    expect((await readConfig(kv, cipher, '/migrations/kb_apps_v1')).value).to.deep.equal({ done: true });
  });

  it('a flag an earlier release wrote encrypted is still read (bare or JSON-quoted), and an unreadable one is an error', async () => {
    const kv = new Kv();
    const sealed = cipher.encrypt(JSON.stringify({ done: true }));
    // Listed flags (registry legacyEncryptedPlain): only these are read through the cipher.
    kv.values.set('/migrations/all_team_v1', sealed);
    kv.values.set('/migrations/app_org_id_v1', JSON.stringify(sealed));
    kv.values.set('/migrations/admin_role_v1', JSON.stringify(LOST));
    expect((await readConfig(kv, cipher, '/migrations/all_team_v1')).value).to.deep.equal({ done: true });
    expect((await readConfig(kv, cipher, '/migrations/app_org_id_v1')).value).to.deep.equal({ done: true });
    expect(await outcome(readConfig(kv, cipher, '/migrations/admin_role_v1'))).to.be.instanceOf(SecretUnavailable);
  });

  it('reads ciphertext under a /migrations/ key the registry does not list as stored, whatever it decrypts to', async () => {
    const kv = new Kv();
    const sealed = cipher.encrypt(JSON.stringify({ done: true }));
    kv.values.set('/migrations/a', sealed);
    expect((await readConfig(kv, cipher, '/migrations/a')).value).to.equal(sealed);
  });
});
