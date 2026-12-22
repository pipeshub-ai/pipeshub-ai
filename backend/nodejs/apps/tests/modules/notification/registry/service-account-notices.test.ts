import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import type { NextFunction } from 'express';
import * as configEvents from '../../../../src/modules/notification/registry/config-events';
import { ServiceAccountsController } from '../../../../src/modules/user_management/controller/service-accounts.controller';

const view = { id: 'sa1', fullName: 'CI bot', isDisabled: false };

function setup() {
  const told = sinon.stub(configEvents, 'notifyConfigChanged').resolves();
  const service = {
    create: sinon.stub().resolves(view),
    update: sinon.stub().resolves({ ...view, isDisabled: true }),
    get: sinon.stub().resolves(view),
    remove: sinon.stub().resolves(),
  };
  const controller = new ServiceAccountsController(service as any);
  const req = {
    user: { userId: 'admin1', orgId: 'org1' },
    params: { id: 'sa1' },
    body: {},
  } as any;
  const res = { status: () => res, json: () => res, send: () => res } as any;
  return { told, service, controller, req, res };
}

describe('service account notices (S17)', () => {
  afterEach(() => sinon.restore());

  it('tells the other admins when one is created, naming it', async () => {
    const { told, controller, req, res } = setup();
    await controller.create(req, res, sinon.stub() as unknown as NextFunction);
    expect(
      told.calledOnceWith(
        configEvents.CONFIG_SERVICE_ACCOUNT_CHANGED,
        'org1',
        'admin1',
        { name: 'CI bot', change: 'created' },
      ),
    ).to.equal(true);
  });

  it('says it was disabled when that is the change', async () => {
    const { told, controller, req, res } = setup();
    req.body = { isDisabled: true };
    await controller.update(req, res, sinon.stub() as unknown as NextFunction);
    expect(told.firstCall.args[3]).to.deep.equal({
      name: 'CI bot',
      change: 'disabled',
    });
  });

  it('names a deleted account from before the delete', async () => {
    const { told, service, controller, req, res } = setup();
    await controller.remove(req, res, sinon.stub() as unknown as NextFunction);
    expect(service.get.calledBefore(service.remove)).to.equal(true);
    expect(told.firstCall.args[3]).to.deep.equal({
      name: 'CI bot',
      change: 'deleted',
    });
  });

  it('tells no one when the change is refused', async () => {
    const { told, service, controller, req, res } = setup();
    service.remove.rejects(new Error('refused'));
    const next = sinon.stub();
    await controller.remove(req, res, next);
    expect(next.calledOnce).to.equal(true);
    expect(told.called).to.equal(false);
  });

  it('has a title and message for each change', () => {
    const d = {
      orgId: 'o',
      bucket: 1,
      name: 'CI bot',
      change: 'deleted' as const,
    };
    expect(configEvents.SERVICE_ACCOUNT_EVENT.title(d)).to.equal(
      'Service account deleted',
    );
    expect(configEvents.SERVICE_ACCOUNT_EVENT.message(d)).to.equal(
      'An admin deleted the service account CI bot.',
    );
  });
});
