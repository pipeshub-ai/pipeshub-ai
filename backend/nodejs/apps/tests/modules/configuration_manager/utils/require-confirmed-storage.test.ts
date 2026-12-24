import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as orgRepo from '../../../../src/libs/repositories/org';
import * as userAdmin from '../../../../src/modules/user_management/services/user-admin.service';
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error';
import {
  isStoragePending,
  requireConfirmedStorage,
  requireConfirmedStorageIn,
  setupRequired,
  useSetupLockedReader,
  useStorageChooserOrg,
} from '../../../../src/modules/configuration_manager/utils/require-confirmed-storage';

const BARE = JSON.stringify({ storageType: 'local' });

const run = async (get: () => Promise<string | null>, orgId?: string) => {
  const next = sinon.spy();
  await requireConfirmedStorage({ get } as never)(
    { user: orgId ? { orgId } : undefined } as never,
    {} as never,
    next,
  );
  return next.firstCall.args[0] as unknown;
};

describe('requireConfirmedStorage', () => {
  const wizard = (onBoardingStatus?: string) =>
    sinon.stub(orgRepo, 'getOrgRepository').returns({
      getOnboardingStatus: async () => ({ onBoardingStatus }),
    } as never);
  afterEach(() => sinon.restore());

  it("asks the choosing organization's wizard, where the build names another one", async () => {
    const asked: string[] = [];
    useStorageChooserOrg(async () => 'root');
    sinon.stub(orgRepo, 'getOrgRepository').returns({
      getOnboardingStatus: async (id: string) => {
        asked.push(id);
        return { onBoardingStatus: id === 'root' ? 'notConfigured' : 'configured' };
      },
    } as never);
    try {
      expect(await run(async () => BARE, 'child')).to.be.instanceOf(SetupRequiredError);
      expect(asked).to.deep.equal(['root']);
    } finally {
      useStorageChooserOrg(async (orgId) => orgId);
    }
  });

  it('refuses while nobody has chosen the storage, on a new or an older install', async () => {
    for (const status of ['notConfigured', 'skipped', undefined]) {
      wizard(status);
      expect(await run(async () => BARE, 'o1')).to.be.instanceOf(SetupRequiredError);
      sinon.restore();
    }
  });

  it('lets through an org that finished the setup wizard', async () => {
    wizard('configured');
    expect(await run(async () => BARE, 'o1')).to.equal(undefined);
  });

  it('lets through a storage that was saved', async () => {
    for (const stored of [
      JSON.stringify({ storageType: 'local', local: '{}' }),
      JSON.stringify({ storageType: 's3', s3: 'x' }),
      null,
    ]) {
      expect(await run(async () => stored)).to.equal(undefined);
    }
  });

  it('lets the upload go on when the setting cannot be read', async () => {
    expect(
      await run(async () => {
        throw new Error('store down');
      }),
    ).to.equal(undefined);
  });

  it('lets the upload go on when the organization lookup hangs', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    sinon.stub(orgRepo, 'getOrgRepository').returns({
      getOnboardingStatus: () => new Promise(() => undefined),
    } as never);
    const [refusal] = await Promise.all([run(async () => BARE, 'o1'), clock.tickAsync(1000)]);
    expect(refusal).to.equal(undefined);
  });
});

describe('isStoragePending', () => {
  afterEach(() => sinon.restore());

  it('waits for a slow organization lookup instead of failing', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    for (const [onBoardingStatus, expected] of [
      ['notConfigured', true],
      ['configured', false],
    ] as const) {
      sinon.stub(orgRepo, 'getOrgRepository').returns({
        getOnboardingStatus: () =>
          new Promise((resolve) => setTimeout(() => resolve({ onBoardingStatus }), 1000)),
      } as never);
      const [pending] = await Promise.all([isStoragePending(BARE, 'o1'), clock.tickAsync(2000)]);
      expect(pending).to.equal(expected);
      (orgRepo.getOrgRepository as sinon.SinonStub).restore();
    }
  });

  it('passes on a failed organization lookup', async () => {
    const failure = new Error('database down');
    sinon.stub(orgRepo, 'getOrgRepository').returns({
      getOnboardingStatus: async () => {
        throw failure;
      },
    } as never);
    const caught = await isStoragePending(BARE, 'o1').catch((error: unknown) => error);
    expect(caught).to.equal(failure);
  });
});

describe('requireConfirmedStorageIn', () => {
  it('lets a request through when the container has no settings store', async () => {
    const next = sinon.spy();
    await requireConfirmedStorageIn({ isBound: () => false } as never)(
      {} as never,
      {} as never,
      next,
    );
    expect(next.calledOnceWithExactly()).to.equal(true);
  });
});

describe('setupRequired', () => {
  const req = { user: { userId: 'u1', orgId: 'o1' } };
  const admin = () => sinon.stub(userAdmin, 'isUserOrgAdmin').resolves(true);

  afterEach(() => {
    useSetupLockedReader(async () => []);
    sinon.restore();
  });

  it('names nothing as locked unless the build says so', async () => {
    admin();
    const error = await setupRequired(req, ['embedding']);
    expect(error.publicDetails).to.deep.equal({ missing: ['embedding'], canFix: true });
  });

  it('does not tell an admin they can fix what is locked for them', async () => {
    admin();
    useSetupLockedReader(async () => ['embedding']);
    const error = await setupRequired(req, ['embedding']);
    expect(error.publicDetails).to.deep.equal({ missing: ['embedding'], locked: ['embedding'] });
  });

  it('keeps canFix when something else missing is theirs to set', async () => {
    admin();
    useSetupLockedReader(async () => ['embedding', 'smtp']);
    const error = await setupRequired(req, ['embedding', 'storage']);
    expect(error.publicDetails).to.deep.equal({
      missing: ['embedding', 'storage'],
      canFix: true,
      locked: ['embedding'],
    });
  });

  it('still refuses when what is locked cannot be read', async () => {
    admin();
    useSetupLockedReader(async () => {
      throw new Error('store down');
    });
    const error = await setupRequired(req, ['embedding']);
    expect(error.publicDetails).to.deep.equal({ missing: ['embedding'], canFix: true });
  });
});
