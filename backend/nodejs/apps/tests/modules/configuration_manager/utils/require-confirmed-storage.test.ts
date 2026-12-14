import 'reflect-metadata';
import { expect } from 'chai';
import { Request, Response } from 'express';
import sinon from 'sinon';
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error';
import { requireConfirmedStorage } from '../../../../src/modules/configuration_manager/utils/require-confirmed-storage';

const run = async (get: () => Promise<string | null>) => {
  const next = sinon.spy();
  await requireConfirmedStorage({ get } as never)(
    {} as Request,
    {} as Response,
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
