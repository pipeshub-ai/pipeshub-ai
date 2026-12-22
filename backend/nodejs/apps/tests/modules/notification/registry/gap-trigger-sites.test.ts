import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import type { NextFunction } from 'express';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import { PatController } from '../../../../src/modules/oauth_provider/controller/pat.controller';
import { resolveTeamUserIds } from '../../../../src/modules/projects/utils/team-membership';

const ORG = '64b000000000000000000001';
const ACTOR = '64b000000000000000000002';
const MEMBER = '64b000000000000000000003';
const OWNER = '64b000000000000000000004';

const settle = async () => {
  for (let i = 0; i < 5; i += 1)
    await new Promise((resolve) => setImmediate(resolve));
};
const page = (members: string[], hasNextPage = false) => ({
  statusCode: 200,
  data: {
    team: { members: members.map((userId) => ({ userId })) },
    pagination: { hasNextPage },
  },
});

describe('notices for people reached through a team, and for another person’s token', () => {
  let emit: sinon.SinonStub;
  const req = (extra: Record<string, unknown>): any => ({
    user: { userId: ACTOR, orgId: ORG },
    params: {},
    body: {},
    query: {},
    headers: {},
    ...extra,
  });

  beforeEach(() => {
    emit = sinon.stub().resolves(true);
    resetNotifier();
    setNotifier(() => ({ emit }) as any);
  });

  afterEach(() => {
    resetNotifier();
    sinon.restore();
  });

  it('collects every page of each team, and skips a team it may not list', async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute');
    execute.onCall(0).resolves(page([MEMBER], true) as any);
    execute.onCall(1).resolves(page([OWNER, MEMBER]) as any);
    execute.onCall(2).resolves({ statusCode: 404 } as any);
    execute.onCall(3).rejects(new Error('down'));

    const ids = await resolveTeamUserIds(req({}), {} as any, ['a', 'b', 'c']);

    expect(ids).to.deep.equal([MEMBER, OWNER]);
    expect(
      await resolveTeamUserIds(req({}), {} as any, undefined),
    ).to.deep.equal([]);
  });

  it('tells the owner when an admin revokes their token, and revokes even if the owner cannot be found', async () => {
    const patService = {
      listAllTokens: sinon.stub().resolves({
        data: [{ id: 't1', userId: OWNER }],
        pagination: { totalPages: 1 },
      }),
      adminRevokeToken: sinon.stub().resolves(),
    };
    const res = { json: sinon.stub() };
    const run = () =>
      PatController.prototype.adminRevokeToken.call(
        Object.assign(Object.create(PatController.prototype), {
          patService,
          logger: { info: sinon.stub() },
        }),
        req({ params: { tokenId: 't1' } }),
        res as any,
        sinon.stub() as unknown as NextFunction,
      );

    await run();
    await settle();
    expect(emit.firstCall.args[0]).to.equal('token.revoked');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([OWNER]);

    emit.resetHistory();
    patService.listAllTokens.rejects(new Error('down'));
    await run();
    await settle();
    expect(patService.adminRevokeToken.calledTwice).to.equal(true);
    expect(res.json.calledTwice).to.equal(true);
    expect(emit.called).to.equal(false);
  });
});
