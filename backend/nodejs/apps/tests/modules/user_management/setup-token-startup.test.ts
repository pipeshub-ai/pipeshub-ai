import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Application } from '../../../src/app';
import { SetupTokenService } from '../../../src/modules/user_management/services/setup-token.service';
import { setOrgRepository } from '../../../src/libs/repositories/org';

describe('Application start-up and the setup token', () => {
  let organisations: number;
  let writes: number;
  let stored: string | null;
  let warn: sinon.SinonStub;

  const start = (
    env: NodeJS.ProcessEnv = {},
    hasOrganisation: () => Promise<boolean> = async () => organisations > 0,
  ) => {
    const service = new SetupTokenService(
      {
        get: async () => stored as never,
        compareAndSet: async (_key: string, _expected: unknown, next: unknown) => {
          stored = next as string;
          return (writes += 1) > 0;
        },
        delete: async () => {
          stored = null;
        },
      },
      { warn, error: sinon.stub() } as never,
      hasOrganisation,
      { SECRET_KEY: 'startup-test-secret-key-0123456789abcdef', ...env },
      (line: string) => void warn(line),
    );
    const app = {
      entityManagerContainer: { get: () => service },
      logger: { warn: sinon.stub() },
    };
    return (Application.prototype as any).announceSetupToken.call(app) as Promise<void>;
  };

  beforeEach(() => {
    organisations = 0;
    writes = 0;
    stored = null;
    warn = sinon.stub();
    setOrgRepository({ countLive: async () => organisations } as never);
  });

  afterEach(() => {
    sinon.restore();
    setOrgRepository();
  });

  it('generates a token on a new install', async () => {
    await start();
    expect(writes).to.equal(1);
  });

  it('generates nothing once an organisation exists', async () => {
    organisations = 1;
    await start();
    expect(writes).to.equal(0);
  });

  it('removes a seed left behind once an organisation exists', async () => {
    organisations = 1;
    stored = 'a'.repeat(32);
    await start();
    expect(stored).to.equal(null);
  });

  it('stops a new install whose preset token is too short', async () => {
    const error = await start({ PIPESHUB_SETUP_TOKEN: 'short' }).then(
      () => expect.fail('started'),
      (e: Error) => e,
    );
    expect(error.message).to.include('shorter than 16');
  });

  it('starts an install with an organisation whatever the preset is', async () => {
    organisations = 1;
    await start({ PIPESHUB_SETUP_TOKEN: 'short' });
  });

  it('does not hold start-up when the organisation count does not answer', async () => {
    setOrgRepository({ countLive: () => new Promise<number>(() => undefined) } as never);
    const clock = sinon.useFakeTimers();
    let done = false;
    const started = start().then(() => (done = true));
    await clock.tickAsync(3_000);
    expect(done).to.equal(true);
    await started;
    expect(writes).to.equal(0);
  });

  it('starts without a token when the organisation count fails', async () => {
    setOrgRepository({ countLive: async () => Promise.reject(new Error('down')) } as never);
    await start({ PIPESHUB_SETUP_TOKEN: 'short' });
    expect(writes).to.equal(0);
  });

  it('shows a stored token even when the count after storing it fails', async () => {
    await start({}, async () => Promise.reject(new Error('down')));
    expect(writes).to.equal(1);
    expect(warn.args.join('\n')).to.match(/Setup token [^:]*: [0-9a-f]{32}/);
  });
});
