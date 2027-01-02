/**
 * A schedule's card answered through the conversation router and its real guard, on a document store: the guard's copy
 * of the chat carries none of the metadata that says which firing made it, so only a whole request shows that Node
 * still finds the schedule and keeps the connection.
 */
import { expect } from 'chai';
import express from 'express';
import { Server } from 'node:http';
import { AddressInfo } from 'node:net';
import { PassThrough } from 'node:stream';
import { Container } from 'inversify';
import sinon from 'sinon';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';
import { getConversationRepository } from '../../../../src/libs/repositories/conversation';
import { InMemoryScheduleStore } from '../../../../src/modules/agent-harness/adapters/in-memory-schedules';
import { ScheduleFirer } from '../../../../src/modules/agent-harness/application/schedule-firer';
import { ScheduleService } from '../../../../src/modules/agent-harness/application/schedule-service';
import { AGENT_HARNESS_SCHEDULES } from '../../../../src/modules/agent-harness/binders/tokens';
import { createScheduleRouter } from '../../../../src/modules/agent-harness/transport/schedule-routes';
import { ConnectionUncheckedError } from '../../../../src/modules/agent-harness/ports/connection-access';
import { useAnsweredConnectionKeeper } from '../../../../src/modules/agent-harness/transport/answered-connection';
import { createConversationalRouter } from '../../../../src/modules/enterprise_search/routes/es.routes';
import { CONVERSATION_TYPES } from '../../../../src/modules/enterprise_search/services/conversation/conversation.types';
import { DefaultConversationGuards } from '../../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards';
import { ProjectServiceAccessAdapter } from '../../../../src/modules/projects/services/project-access.adapter';
import { turnDeps } from '../../enterprise_search/helpers/turn-deps';
import { testControlPlane } from '../../control-plane/support/in-memory';
import {
  aFiring,
  aSchedule,
  FakeActors,
  FakeAdmission,
  FakeSetting,
  FakeTriggerSettings,
  TestClock,
} from './schedules';

const APPROVAL = 'a1b2c3d4e5f60718293a4b5c6d7e8f90';

export function describeAnsweredConnectionRoute(newId: () => string): void {
  const org = newId();
  const person = newId();
  let server: Server;
  let store: InMemoryScheduleStore;
  let sent: Record<string, string> | undefined;
  /** The app of the card's connection, as the connectors service would say; it is silent while this throws. */
  let appOf: () => Promise<string>;

  const inOrg = <T>(work: () => Promise<T>): Promise<T> =>
    runWithOrgContext(makeOrgContext({ orgId: org, userId: person, kind: 'user', source: 'jwt' }), work);

  beforeEach(async () => {
    sent = undefined;
    appOf = async () => 'jira';
    store = new InMemoryScheduleStore(new TestClock(Date.parse('2026-07-01T00:00:00.000Z')));
    const actors = new FakeActors();
    const setting = new FakeSetting();
    const service = new ScheduleService({
      transaction: testControlPlane(), store,
      firer: new ScheduleFirer({ store, admission: new FakeAdmission(), actors, setting }),
      actors, setting, triggers: new FakeTriggerSettings(), slackBots: { hasBot: async () => true },
      agentVersions: { resolve: async () => 1 },
    });
    sinon.stub(AIServiceCommand.prototype, 'executeStream').callsFake(function (this: unknown) {
      sent = (this as { scheduledTurn?: Record<string, string> }).scheduledTurn;
      const stream = new PassThrough();
      setImmediate(() => stream.end());
      return Promise.resolve(stream) as never;
    });
    const pass = () => (_req: express.Request, _res: express.Response, next: express.NextFunction) => next();
    const container = new Container();
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (req: express.Request, _res: express.Response, next: express.NextFunction) => {
        (req as express.Request & { user: unknown }).user = { userId: person, orgId: org, tokenClass: 'session' };
        void inOrg(async () => next());
      },
      scopedTokenValidator: pass,
    });
    container.bind('AppConfig').toConstantValue({
      aiBackend: 'http://127.0.0.1:9', connectorBackend: 'http://127.0.0.1:9', jwtSecret: 'j', scopedJwtSecret: 's',
    });
    container.bind(AGENT_HARNESS_SCHEDULES).toConstantValue(service);
    container.bind(CONVERSATION_TYPES.ConversationGuards)
      .toConstantValue(new DefaultConversationGuards({ projects: new ProjectServiceAccessAdapter() }));
    container.bind(CONVERSATION_TYPES.ConversationTurnDeps).toConstantValue(turnDeps());
    // Composes the keeper, as the app does when it mounts the schedules.
    createScheduleRouter(container, { usable: async () => true, appOf: () => appOf() });
    const app = express();
    app.use(express.json());
    app.use('/api/v1/conversations', createConversationalRouter(container));
    app.use(ErrorMiddleware.handleError());
    server = app.listen(0);
    await new Promise((resolve) => server.once('listening', resolve));
  });

  afterEach(async () => {
    useAnsweredConnectionKeeper(undefined);
    sinon.restore();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });

  /** A schedule's own chat with its card for `inst-a` open, and the owner's allow to it. */
  const firedChat = async (holds?: string) => {
    const chat = newId();
    const schedule = await store.create(aSchedule({ orgId: org, actorId: person }), { perActor: 5, perOrg: 5 });
    const { firing } = await store.claimSlot(aFiring(schedule, { orgId: org, slotKey: 'm:1' }));
    await store.settle(org, firing.id, { status: 'admitted', runner: 'harness', runRef: chat, runId: chat, sessionId: chat, watchUntil: 2 }, 1);
    await inOrg(async () => {
      const repository = getConversationRepository();
      await repository.createSession({
        id: chat, orgId: org, userId: person, initiator: person, title: 'Weekly bug', lastActivityAt: Date.now(),
        status: 'Complete', sessionType: 'chat',
        metadata: { origin: { kind: 'schedule', scheduleId: schedule.id, firingId: firing.id } },
      });
      const at = new Date();
      await repository.appendMessages(chat, org, [
        { messageType: 'user_query', content: 'File the weekly bug', authorUserId: person, createdAt: at, updatedAt: at },
        {
          messageType: 'bot_response', content: 'Waiting for your approval.', requestedBy: person, createdAt: at, updatedAt: at,
          parts: [{
            type: 'tool_call', toolCallId: 'call-1', toolName: 'create_issue', status: 'awaiting_approval',
            approval: {
              approvalId: APPROVAL, instanceId: 'inst-a', source: 'toolset', readOnly: false,
              expiresAt: Date.now() + 15 * 60_000,
            },
          }],
        },
      ] as never);
    });
    if (holds !== undefined) await store.keepConnection(org, schedule.id, 'jira', holds);
    const allow = async () => {
      const response = await fetch(
        `http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/conversations/${chat}/messages/stream`,
        {
          method: 'POST',
          headers: { 'content-type': 'application/json', authorization: 'Bearer person' },
          body: JSON.stringify({ query: 'Tool approval: allow', toolApproval: { approvalId: APPROVAL, decision: 'allow' } }),
        },
      );
      return { status: response.status, text: await response.text() };
    };
    const rows = () => inOrg(() => getConversationRepository().listMessages(chat, { orgId: org } as never));
    return { schedule, allow, rows };
  };

  it('keeps the connection of the card the owner allows, and sends it with the turn', async () => {
    const { schedule, allow } = await firedChat();

    const answered = await allow();

    expect(answered.status, answered.text).to.equal(200);
    expect((await store.get(org, schedule.id))?.connections).to.deep.equal({ jira: 'inst-a' });
    expect(sent, answered.text).to.deep.equal({
      'x-pipeshub-schedule-id': schedule.id,
      'x-pipeshub-schedule-connections': JSON.stringify({ jira: 'inst-a' }),
    });
  });

  it('with the connectors service silent, writes nothing through another connection and leaves the card open', async () => {
    const { schedule, allow, rows } = await firedChat('inst-b');
    appOf = async () => {
      throw new ConnectionUncheckedError('no answer');
    };
    const before = await rows();

    const refused = await allow();

    expect(refused.status, refused.text).to.equal(503);
    expect(JSON.parse(refused.text).error.code).to.equal('SCHEDULE_CONNECTION_UNCHECKED');
    expect(sent).to.equal(undefined);
    expect(await rows()).to.have.length(before.length);
    expect((await store.get(org, schedule.id))?.connections).to.deep.equal({ jira: 'inst-b' });

    // The card is still open: the same answer is taken once the service is back, with what the schedule holds.
    appOf = async () => 'jira';
    const taken = await allow();
    expect(taken.status, taken.text).to.equal(200);
    expect(JSON.parse(sent!['x-pipeshub-schedule-connections']!)).to.deep.equal({ jira: 'inst-b' });
  });
}
