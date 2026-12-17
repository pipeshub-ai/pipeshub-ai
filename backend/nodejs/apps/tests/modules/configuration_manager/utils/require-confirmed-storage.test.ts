import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as orgRepo from '../../../../src/libs/repositories/org';
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error';
import {
  requireConfirmedStorage,
  requireConfirmedStorageIn,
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
