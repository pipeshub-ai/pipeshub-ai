import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error';
import {
  requireConfirmedStorage,
  requireConfirmedStorageIn,
} from '../../../../src/modules/configuration_manager/utils/require-confirmed-storage';

const run = async (get: () => Promise<string | null>) => {
  const next = sinon.spy();
  await requireConfirmedStorage({ get } as never)(
    {} as never,
    {} as never,
    next,
  );
  return next.firstCall.args[0] as unknown;
};

describe('requireConfirmedStorage', () => {
  it('refuses while a new install has not confirmed its storage', async () => {
    const error = await run(async () =>
      JSON.stringify({ storageType: 'local', confirmPending: true }),
    );
    expect(error).to.be.instanceOf(SetupRequiredError);
  });

  it('lets an upgraded or saved install through', async () => {
    for (const stored of [
      JSON.stringify({ storageType: 'local' }),
      JSON.stringify({ storageType: 'local', local: '{}' }),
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
