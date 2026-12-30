import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import 'reflect-metadata';
import crypto from 'node:crypto';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  SETUP_TOKEN_KEY,
  SetupTokenService,
} from '../../../../src/modules/user_management/services/setup-token.service';
import { InMemoryKeyValueStore } from '../../../../src/libs/keyValueStore/providers/InMemoryKeyValueStore';
import { redactSecretsInText } from '../../../../src/libs/utils/log-redaction.utils';
import { classify } from '../../../../src/libs/secrets/secretKeys';

/** The three calls the service makes, on the in-memory store the KV service would sit on. */
const storeOver = (kv: InMemoryKeyValueStore<string>) => ({
  get: <T>(key: string) => kv.getKey(key) as Promise<T | null>,
  compareAndSet: <T>(key: string, expected: T | null, next: T) =>
    kv.compareAndSet(key, expected as string | null, next as string),
});

const SECRET_KEY = 'unit-test-secret-key-0123456789abcdef';

describe('SetupTokenService', () => {
  let kv: InMemoryKeyValueStore<string>;
  /** Everything the operator can read: the printed lines, then what went through the logger. */
  let lines: string[];
  /** How many organisations the install has ever had, removed ones too. */
  let ever: number;
  const logger = {
    warn: (message: string) => lines.push(message),
    error: (message: string) => lines.push(message),
  };
  const print = (line: string) => void lines.push(line);
  const replica = (env: NodeJS.ProcessEnv = {}, store = storeOver(kv), log: unknown = logger) =>
    new SetupTokenService(store, log as never, async () => ever, { SECRET_KEY, ...env }, print);
  const loggedTokens = () =>
    lines.flatMap((line) => line.match(/\b[0-9a-f]{32}\b/g) ?? []);
  const refusal = async (promise: Promise<unknown>) =>
    promise.then(
      () => expect.fail('the token was accepted'),
      (error: any) => error,
    );

  beforeEach(() => {
    kv = new InMemoryKeyValueStore<string>();
    lines = [];
    ever = 0;
  });
  afterEach(() => sinon.restore());

  it('keeps its key out of the encrypted keys, so it holds a plain value', () => {
    expect(classify(SETUP_TOKEN_KEY)).to.equal('plain');
  });

  it('shows a 128-bit token and stores only a random seed, which is not the token', async () => {
    await replica().announce();

    const [token] = loggedTokens();
    expect(token).to.have.length(32);
    const stored = await kv.getKey(SETUP_TOKEN_KEY);
    expect(stored).to.match(/^[0-9a-f]{32}$/);
    expect(await kv.getAllKeys()).to.deep.equal([SETUP_TOKEN_KEY]);
    expect(stored).to.not.equal(token);
  });

  it('needs SECRET_KEY as well as the stored seed to make the token', async () => {
    await replica().announce();
    const [token] = loggedTokens();

    await refusal(replica({ SECRET_KEY: 'another-secret-key-0123456789abcdef' }).verify(token));
    const error = await refusal(replica({ SECRET_KEY: '' }).announce());
    expect(error.message).to.include('SECRET_KEY');
  });

  it('shows the token where no log level can drop it', async () => {
    const silent = { warn: () => undefined, error: () => undefined };
    const out = sinon.spy(process.stdout, 'write');
    await new SetupTokenService(storeOver(kv), silent as never, async () => 0, { SECRET_KEY }).announce();
    const written = out.args.map((a) => String(a[0])).join('');
    out.restore();

    expect(written).to.match(/Setup token [^\n]*: [0-9a-f]{32}\n/);
  });

  it('logs the token in a form the log redactor leaves readable', async () => {
    await replica().announce();
    const line = lines.find((l) => loggedTokens().some((t) => l.includes(t)))!;
    expect(redactSecretsInText(line)).to.equal(line);
  });

  it('gives two replicas starting together one token', async () => {
    await Promise.all([replica().announce(), replica().announce()]);

    expect(new Set(loggedTokens()).size).to.equal(1);
    await replica().verify(loggedTokens()[0]);
  });

  it('shows the same token again at every start until the organisation exists', async () => {
    await replica().announce();
    const [token] = loggedTokens();
    lines = [];

    await replica().announce();

    expect(loggedTokens()).to.deep.equal([token]);
    await replica().verify(token);
  });

  it('shows the token when the store saved the seed and then reported a failure', async () => {
    const store = storeOver(kv);
    const save = store.compareAndSet;
    store.compareAndSet = async (key, expected, next) => {
      await save(key, expected, next);
      throw new Error('cache invalidation timed out');
    };

    await replica({}, store).announce();

    expect(loggedTokens()).to.have.length(1);
    await replica().verify(loggedTokens()[0]);
  });

  it('fails, showing nothing, when the seed could not be saved', async () => {
    const store = storeOver(kv);
    store.compareAndSet = async () => {
      throw new Error('store down');
    };

    await refusal(replica({}, store).announce());
    await refusal(replica({}, store).verify('anything-at-all-here'));
    expect(loggedTokens()).to.deep.equal([]);
  });

  it('refuses a missing, empty, non-string or wrong token', async () => {
    await replica().announce();
    for (const given of [undefined, '', '   ', 42, ['x'], { a: 1 }]) {
      const error = await refusal(replica().verify(given));
      expect(error.statusCode).to.equal(403);
      expect(error.metadata.reasonCode).to.equal('setup_token_required');
    }
    const stored = (await kv.getKey(SETUP_TOKEN_KEY))!;
    for (const given of ['a'.repeat(32), stored, loggedTokens()[0]!.slice(0, 31)]) {
      const error = await refusal(replica().verify(given));
      expect(error.statusCode).to.equal(403);
      expect(error.metadata.reasonCode).to.equal('setup_token_invalid');
      expect(error.message).to.not.include(given);
    }
  });

  it('shows a token on the first check when none was made at start-up, and not on later checks', async () => {
    const running = replica();
    await refusal(running.verify('a-guess-at-the-token'));
    await refusal(running.verify('another-guess-at-the-token'));

    expect(loggedTokens()).to.have.length(1);
    await running.verify(loggedTokens()[0]);
  });

  it('replaces a stored value that is not a seed rather than use it', async () => {
    await kv.setWithExpiry(SETUP_TOKEN_KEY, 'garbage', 60);

    await refusal(replica().verify('garbage'));

    expect(await kv.getKey(SETUP_TOKEN_KEY)).to.match(/^[0-9a-f]{32}$/);
  });

  it('refuses a used token once an organisation has been made, with nothing written to retire it', async () => {
    await replica().announce();
    const [used] = loggedTokens();
    const seed = await kv.getKey(SETUP_TOKEN_KEY);

    ever = 1; // made, and removed since or not: its record stays

    await refusal(replica().verify(used));
    expect(await kv.getKey(SETUP_TOKEN_KEY)).to.equal(seed);
  });

  it('shows the next token on the first check after that, once, and accepts it', async () => {
    const running = replica();
    await running.announce();
    ever = 1;
    lines = [];

    await refusal(running.verify('a-guess-at-the-token'));
    await refusal(running.verify('another-guess-at-it'));

    expect(loggedTokens()).to.have.length(1);
    await running.verify(loggedTokens()[0]);
  });

  it('refuses the sign-up when the organisations cannot be counted', async () => {
    const service = new SetupTokenService(
      storeOver(kv),
      logger as never,
      async () => Promise.reject(new Error('database down')),
      { SECRET_KEY },
      print,
    );
    const error = await refusal(service.verify('anything-at-all-here'));
    expect(error.message).to.equal('database down');
    expect(loggedTokens()).to.deep.equal([]);
  });

  it('compares the digests in constant time', async () => {
    await replica().announce();
    const compare = sinon.spy(crypto, 'timingSafeEqual');

    await replica().verify(loggedTokens()[0]);

    expect(compare.calledOnce).to.equal(true);
  });

  it('tells the reader to search for the words the log line starts with', async () => {
    await replica().announce();
    const error = await refusal(replica().verify('wrong'));

    const searched = /search for "([^"]+)"/.exec(error.message)![1]!;
    expect(lines.some((line) => line.includes(searched))).to.equal(true);
  });

  describe('preset by PIPESHUB_SETUP_TOKEN', () => {
    const env = { PIPESHUB_SETUP_TOKEN: '  preset-token-0123456789\n' };

    it('accepts it on every replica, stores nothing and never logs it', async () => {
      await replica(env).announce();
      await replica(env).verify('preset-token-0123456789');

      expect(await kv.getAllKeys()).to.deep.equal([]);
      expect(lines.join('\n')).to.not.include('preset-token-0123456789');
    });

    it('stays valid after an organisation has been made: the value is the operator\'s to change', async () => {
      ever = 3;
      await replica(env).verify('preset-token-0123456789');
    });

    it('replaces a generated token', async () => {
      await replica().announce();
      const [generated] = loggedTokens();

      await refusal(replica(env).verify(generated));
      await replica(env).verify('preset-token-0123456789');
    });

    it('refuses everything when it is too short, instead of generating another', async () => {
      const short = { PIPESHUB_SETUP_TOKEN: 'short' };
      await refusal(replica(short).verify('short'));
      expect(await kv.getAllKeys()).to.deep.equal([]);
    });

    it('is refused at start-up when too short, and accepted otherwise', () => {
      expect(() => replica({ PIPESHUB_SETUP_TOKEN: 'short' }).assertPresetUsable()).to.throw(
        /PIPESHUB_SETUP_TOKEN is shorter than 16/,
      );
      expect(() => replica(env).assertPresetUsable()).to.not.throw();
      expect(() => replica().assertPresetUsable()).to.not.throw();
    });

    // The same cases the chart and the install scripts are tested with.
    const cases = JSON.parse(
      readFileSync(
        join(__dirname, '../../../../../../../deployment/tests/setup-token-cases.json'),
        'utf8',
      ),
    ) as Array<{ name: string; value: string; fault: string }>;
    for (const { name, value, fault } of cases) {
      it(`${fault ? 'refuses' : 'accepts'} a preset of ${name}`, async () => {
        const service = replica({ PIPESHUB_SETUP_TOKEN: value });

        if (fault) {
          expect(() => service.assertPresetUsable()).to.throw(fault);
          await refusal(service.verify(value));
        } else {
          service.assertPresetUsable();
          await service.verify(value);
        }
      });
    }

    it('does not take a token sent with characters that only Unicode calls blank', async () => {
      const service = replica(env);
      await service.verify(' \t preset-token-0123456789\r\n');
      for (const given of ['\ufeffpreset-token-0123456789', 'preset-token-0123456789\u00a0']) {
        await refusal(service.verify(given));
      }
    });

    it('reads a blank value as unset', async () => {
      await replica({ PIPESHUB_SETUP_TOKEN: '  ' }).announce();
      expect(loggedTokens()).to.have.length(1);
    });
  });

  it('lets a store failure through rather than allow the sign-up', async () => {
    const broken = storeOver(kv);
    broken.get = sinon.stub().rejects(new Error('store down'));
    const error = await refusal(
      new SetupTokenService(broken, logger as never, async () => 0, { SECRET_KEY }, print).verify('anything-at-all-here'),
    );
    expect(error.message).to.equal('store down');
  });
});
