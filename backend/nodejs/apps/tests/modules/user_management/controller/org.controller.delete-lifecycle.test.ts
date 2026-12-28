import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { OrgController } from '../../../../src/modules/user_management/controller/org.controller';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { InMemorySlackUserLinks } from '../../../support/slack/in-memory-slack-links';
import { setSlackUserLinkRepository } from '../../../../src/libs/repositories/slack-user-link';
import {
  installOrgLifecycleService,
  OrgLifecycleService,
} from '../../../../src/modules/user_management/services/org-lifecycle.service';
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service';

describe('OrgController delete: deletedAt and deactivation', () => {
  // The delete reads the admins to mail; there is no database here.
  beforeEach(() => {
    sinon.stub(userAdminService, 'findOrgAdminUserIds').resolves([]);
  });
  const orgId = '507f1f77bcf86cd799439012';
  let controller: OrgController;
  let logger: any;
  let req: any;
  let res: any;
  let next: sinon.SinonStub;
  let deactivate: sinon.SinonStub;

  beforeEach(() => {
    // The delete may erase the org's Slack links (when erasure on delete is on): in memory here.
    setSlackUserLinkRepository(new InMemorySlackUserLinks());
    logger = { debug: sinon.stub(), info: sinon.stub(), error: sinon.stub(), warn: sinon.stub() };
    const events = { start: sinon.stub().resolves(), stop: sinon.stub().resolves(), publishEvent: sinon.stub().resolves() };
    controller = new OrgController({ frontendUrl: 'x', scopedJwtSecret: 's' } as any, {} as any, logger, events as any);
    req = { user: { userId: 'u1', orgId }, body: { confirmName: 'Acme' }, params: {}, query: {}, headers: {} };
    res = { status: sinon.stub().returnsThis(), json: sinon.stub().returnsThis() };
    next = sinon.stub();
    deactivate = sinon.stub().resolves({ apps: 0, users: 0 });
    installOrgLifecycleService({ deactivate } as unknown as OrgLifecycleService);
  });

  afterEach(() => {
    installOrgLifecycleService(null);
    setSlackUserLinkRepository();
    sinon.restore();
  });

  const stubOrg = (extra: Record<string, unknown> = {}) => {
    const org = { _id: orgId, registeredName: 'Acme', isDeleted: false, save: sinon.stub().resolves(), ...extra };
    sinon.stub(Org, 'findOne').resolves(org as any);
    return org as typeof org & { deletedAt?: Date; deletedByUser?: string };
  };

  it('delete stamps deletedAt and calls deactivate', async () => {
    const org = stubOrg();
    await controller.deleteOrganization(req, res, next);
    expect(next.called).to.equal(false);
    expect(org.isDeleted).to.equal(true);
    expect(org.deletedAt).to.be.instanceOf(Date);
    expect(org.deletedByUser).to.equal('u1');
    expect(deactivate.calledOnceWithExactly(orgId)).to.equal(true);
    expect(res.status.calledWith(200)).to.equal(true);
  });

  it('keeps an earlier deletedAt, so the grace window does not restart', async () => {
    const earlier = new Date('2026-01-01T00:00:00Z');
    const org = stubOrg({ deletedAt: earlier });
    await controller.deleteOrganization(req, res, next);
    expect(org.deletedAt).to.equal(earlier);
  });

  it('a deactivate failure does not fail the request', async () => {
    stubOrg();
    deactivate.rejects(new Error('queue down'));
    await controller.deleteOrganization(req, res, next);
    expect(next.called).to.equal(false);
    expect(res.status.calledWith(200)).to.equal(true);
    expect(logger.error.calledOnce).to.equal(true);
  });
});
