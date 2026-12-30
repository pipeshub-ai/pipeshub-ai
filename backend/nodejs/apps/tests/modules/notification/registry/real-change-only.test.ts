/// <reference types="mocha" />
import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import { MongoProjectRepository } from '../../../../src/libs/repositories/project/mongo';
import {
  ACCOUNT_EVENTS,
  USER_ROLE_CHANGED,
} from '../../../../src/modules/notification/registry/account-events';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import { upsertProjectMembers } from '../../../../src/modules/projects/controller/project.controller';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';

describe('notices that follow only a real change', () => {
  afterEach(() => {
    resetNotifier();
    sinon.restore();
  });

  it('keys a role change and its undoing in the same minute apart', () => {
    const def = ACCOUNT_EVENTS.find((e) => e.type === USER_ROLE_CHANGED)!;
    const up = {
      subjectId: 'u',
      bucket: 1,
      previousRole: 'member',
      role: 'admin',
    };
    expect(def.dedupeKey!(up)).to.equal(def.dedupeKey!({ ...up }));
    expect(def.dedupeKey!(up)).to.not.equal(
      def.dedupeKey!({ ...up, previousRole: 'admin', role: 'member' }),
    );
  });

  it('does not call a role change on an existing member a new share', async () => {
    const emit = sinon.stub().resolves(true);
    setNotifier(() => ({ emit }) as any);
    sinon.stub(MongoProjectRepository.prototype, 'getLive').resolves(null);
    sinon.stub(MongoProjectRepository.prototype, 'accessMark').resolves(null);
    sinon
      .stub(MongoProjectRepository.prototype, 'moveAccessMark')
      .resolves(true);
    sinon
      .stub(ProjectService, 'findExistingUserIds')
      .resolves(new Set(['had', 'new']));
    sinon.stub(ProjectService, 'withMemberNames').resolves([] as any);
    sinon
      .stub(ProjectService, 'upsertMembers')
      .callsFake(async (_o, _u, _p, _m, onPrevious) => {
        await onPrevious?.([{ principalId: 'had', principalType: 'user' }]);
        return { _id: 'p1', name: 'Launch', members: [] } as any;
      });
    const members = [
      { principalId: 'had', principalType: 'user', role: 'editor' },
      { principalId: 'new', principalType: 'user', role: 'viewer' },
    ];
    await upsertProjectMembers({} as any)(
      {
        user: { userId: 'owner', orgId: 'o' },
        params: { projectId: 'p1' },
        body: { members },
        headers: {},
      } as any,
      { status: sinon.stub().returnsThis(), json: sinon.stub() } as any,
      sinon.stub() as any,
    );
    for (let i = 0; i < 5; i += 1)
      await new Promise((resolve) => setImmediate(resolve));
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal(['new']);
  });
});
