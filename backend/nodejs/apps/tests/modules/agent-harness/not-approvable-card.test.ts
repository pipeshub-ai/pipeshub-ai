/**
 * 8f: an honest card. In a shared chat whose run read sources not everyone in it can open, the host's own checks
 * refuse a write however the ask is answered. The worker says so with the ask (`interaction.explained`
 * `notApprovable`); the card's authority read names those asks for whoever could otherwise approve them, the card
 * offers Deny only, and the decision route refuses an approval of one from the journal as it is at decision time,
 * never from what a card was told. The reason names no source and no person. The store side (the authoritative
 * refusal where the ask resolves) is in the execution-store contract (`control.ts`, 8f).
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { canonicalJsonBytes } from '../../../src/modules/agent-harness/contracts/canonical-json';
import { InMemoryApproverDirectory } from '../../../src/modules/agent-harness/adapters/in-memory-interactions';
import { ApprovalQueueService } from '../../../src/modules/agent-harness/application/approval-queue';
import {
  DecideInteraction,
  SessionInteractionService,
} from '../../../src/modules/agent-harness/application/session-interactions';
import { batchExclusion } from '../../../src/modules/agent-harness/domain/approval-pattern';
import { HarnessConflictError } from '../../../src/modules/agent-harness/domain/errors';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import {
  APPROVAL_NOT_APPROVABLE_FEATURE,
  NODE_CAPABILITIES,
} from '../../../src/modules/agent-harness/domain/node-capabilities';
import {
  APPROVAL_NOT_POSSIBLE_MESSAGE,
  notApprovableAsks,
  notApprovableOf,
  openNotApprovableAsks,
} from '../../../src/modules/agent-harness/domain/not-approvable';
import { inlineContentRef } from '../../../src/modules/agent-harness/domain/run-content';
import { SessionExecutionScope } from '../../../src/modules/agent-harness/ports/chat-session-repository';
import { assertNotLogged, createMockLogger } from '../../helpers/mock-logger';
import { approvalReason, foldTimeline } from '../../../src/modules/agent-harness/projection/timeline';
import { transportError } from '../../../src/modules/agent-harness/transport/errors';
import { ERROR_CODES } from '../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/errors';
import { NOT_APPROVABLE_REASONS } from '../../../src/modules/agent-harness/contracts/generated/core/enums';
import { interactionExplainedEventSchema } from '../../../src/modules/agent-harness/contracts/generated/core/events/interaction-explained';

const ORG = 'org-1';
const BLOCKED = 'ix.approve.t1.0';
const FREE = 'ix.approve.t1.1';

let seq = 0;
const event = (type: string, data: Record<string, unknown>, writer = 'worker'): JournalEvent =>
  ({
    orgId: ORG,
    sessionId: 'ses-1',
    streamId: 'ses-1',
    seq: (seq += 1),
    runId: 'run-1',
    attemptId: 'run-1.a1',
    fence: 1,
    type,
    schemaVersion: 1,
    critical: !type.startsWith('x.') && type !== 'interaction.explained',
    ts: '2026-12-11T09:00:00.000Z',
    writer,
    visibility: 'owner',
    data,
  }) as JournalEvent;

/** The worker's ask for a Jira create after the run read restricted sources in a shared chat. */
const SOURCE_TITLE = 'Q3 Board Pack';
const PERSON = 'priya.sharma@acme.example';
const FIRST_NAME = 'Priya';
const LAST_NAME = 'Sharmawala';
/** The held call's arguments: the person's email rides in them, as an assignee would. */
const ARGS = { summary: 'x', assignee: PERSON };

const explained = (interactionId: string, notApprovable?: unknown): JournalEvent =>
  event('interaction.explained', {
    interactionId,
    rule: 'flow_external_write',
    toolId: 'jira@default/create_issue',
    sensitivity: 'private',
    // What the ask may show its asker, and what must never reach a log or another reader: a source and a person.
    sources: [{ title: SOURCE_TITLE, recordId: 'rec-9', url: `https://drive.example/u/${PERSON}/rec-9` }],
    moreSources: 0,
    destination: { label: `${FIRST_NAME} ${LAST_NAME} <${PERSON}>`, key: `sha256:${'2'.repeat(64)}` },
    conversationGrant: false,
    ...(notApprovable !== undefined ? { notApprovable } : {}),
  });

/** A held call, its reason (when the worker gave one) journaled just before its request, as the worker commits them. */
const ask = (interactionId: string, callId: string, notApprovable?: unknown): JournalEvent[] => [
  event('model.response', {
    messageRef: inlineContentRef(
      canonicalJsonBytes({ text: '', toolCalls: [{ id: callId, name: 'jira_create', args: ARGS }] }),
    ),
    toolCalls: [{ callId, modelName: 'jira_create', argsDigest: `sha256:${'c'.repeat(64)}` }],
    usage: { inputTokens: 0, outputTokens: 0 },
    provider: 'p',
    transport: 't',
  }),
  event('x.pipeshub.tool.call_presented', {
    callId,
    toolName: 'jira.create_issue',
    argsJson: JSON.stringify(ARGS),
    argsSummary: 'Create “x”',
  }),
  explained(interactionId, notApprovable),
  event('interaction.requested', { interactionId, kind: 'approval', bindingDigest: `sha256:${'a'.repeat(64)}` }),
];

const resolved = (interactionId: string, decision: string): JournalEvent =>
  event('interaction.resolved', { interactionId, decision, by: 'p_x', channel: 'web' }, 'node');

/** One ask approving can't make run, one it can. */
const journal = (): JournalEvent[] => [
  event('turn.started', { turn: 1 }),
  ...ask(BLOCKED, 'c1', 'shared_sources'),
  ...ask(FREE, 'c2'),
];

const RUN = {
  runId: 'run-1',
  orgId: ORG,
  sessionId: 'ses-1',
  actorId: 'u-asker',
  harnessMajor: 2,
  status: 'waiting_approval',
  revision: 3,
  updatedAt: 100,
  openInteractions: [BLOCKED, FREE],
} as unknown as HarnessRun;

/** The asker owns the chat; a colleague reads it shared; an approver and an admin are outside it. */
const PARTICIPANTS: Record<string, 'owner' | 'viewer'> = { 'u-asker': 'owner', 'u-colleague': 'viewer' };

function world(events: JournalEvent[] = journal()) {
  const current = { events };
  const resolve = sinon.stub().callsFake(async () => ({ commandId: 'c', run: RUN, firstEventSeq: 1, lastEventSeq: 1 }));
  const logger = createMockLogger();
  const warn = logger.warn;
  const executions = {
    get: async (orgId: string, runId: string) => (orgId === ORG && runId === RUN.runId ? RUN : null),
    interactionDecisions: sinon.stub().resolves(new Map()),
    // What the decision route reads: the journal as it is now.
    notApprovableAsks: sinon.spy(async (run: HarnessRun) =>
      run.harnessMajor === 2 ? openNotApprovableAsks(current.events) : new Map(),
    ),
  };
  const service = new SessionInteractionService({
    executions: executions as never,
    interactions: { resolve, resolveAll: resolve } as never,
    sessions: {
      findStreamAccess: async (scope: SessionExecutionScope) => {
        const role = PARTICIPANTS[scope.actorId];
        return role === undefined ? null : { audience: role === 'owner' ? 'owner' : 'shared' };
      },
    } as never,
    roles: { roleOf: async (scope: SessionExecutionScope) => PARTICIPANTS[scope.actorId] ?? null },
    approvers: new InMemoryApproverDirectory(
      new Map([[ORG, new Set(['u-approver'])]]),
      new Map([[ORG, new Set(['u-admin'])]]),
    ),
    logger: logger as never,
  });
  const queue = new ApprovalQueueService(
    {
      pendingApprovalRuns: async () => [RUN],
    },
    service,
    { approvals: async () => foldTimeline(current.events, RUN.runId).approvals },
    undefined,
    { othersRuns: (_viewer, standing) => Promise.resolve(standing.isApprover || standing.isOrgAdmin) },
  );
  const scope = (actorId: string): SessionExecutionScope => ({ orgId: ORG, actorId, sessionId: 'ses-1' });
  const decide = (over: Partial<DecideInteraction> = {}): DecideInteraction => ({
    orgId: ORG,
    actorId: 'u-asker',
    sessionId: 'ses-1',
    runId: 'run-1',
    interactionId: BLOCKED,
    decision: 'approved',
    idempotencyKey: 'k-1',
    channel: 'web',
    ...over,
  });
  return { service, queue, resolve, warn, logger, executions, current, scope, decide };
}

const refusal = async (work: Promise<unknown>): Promise<HarnessConflictError> => {
  try {
    await work;
  } catch (error) {
    return error as HarnessConflictError;
  }
  throw new Error('expected a refusal');
};

describe('8f: a card the server knows approving cannot make run', () => {
  describe('the worker’s reason', () => {
    it('reads the reason the worker gave, and only its own codes; anything else is the general one', () => {
      expect(notApprovableOf({ notApprovable: 'shared_answer' })).to.equal('shared_answer');
      expect(notApprovableOf({ notApprovable: 'shared_skill' })).to.equal('shared_skill');
      expect(notApprovableOf({ notApprovable: 'something_new' })).to.equal('shared_sources');
      expect(notApprovableOf({ notApprovable: 7 })).to.equal('shared_sources');
      expect(notApprovableOf({ notApprovable: null })).to.equal(null);
      expect(notApprovableOf({})).to.equal(null);
      expect(NOT_APPROVABLE_REASONS).to.deep.equal(['shared_sources', 'shared_answer', 'shared_skill']);
    });

    it('takes it from the worker only, and lists only the asks still open', () => {
      const forged = event('interaction.explained', { interactionId: FREE, notApprovable: 'shared_sources' }, 'node');
      expect([...notApprovableAsks([...journal(), forged])]).to.deep.equal([[BLOCKED, 'shared_sources']]);
      expect([...openNotApprovableAsks(journal())]).to.deep.equal([[BLOCKED, 'shared_sources']]);
      expect(openNotApprovableAsks([...journal(), resolved(BLOCKED, 'denied')]).size).to.equal(0);
    });

    it('the timeline carries it on the approval’s reason, and the event validates', () => {
      const approvals = foldTimeline(journal(), 'run-1').approvals;
      const blocked = approvals.find((a) => a.interactionId === BLOCKED);
      const free = approvals.find((a) => a.interactionId === FREE);
      expect(blocked?.reason?.notApprovable).to.equal('shared_sources');
      expect(free?.reason).to.not.have.property('notApprovable');
      expect(approvalReason({ rule: 'flow_external_write', notApprovable: 'shared_skill' })).to.include({
        notApprovable: 'shared_skill',
      });
      const parsed = interactionExplainedEventSchema.safeParse({ ...explained(BLOCKED, 'shared_answer') });
      expect(parsed.success, JSON.stringify(parsed.error?.issues)).to.equal(true);
      const bad = interactionExplainedEventSchema.safeParse({ ...explained(BLOCKED, 'Q3 plan, owned by bob') });
      expect(bad.success).to.equal(false);
    });

    it('no batch decides it', () => {
      expect(
        batchExclusion({
          toolName: 'jira.create_issue',
          reason: { rule: 'flow_external_write', conversationGrant: false, notApprovable: 'shared_sources' },
        } as never),
      ).to.equal('not_approvable');
      expect(
        batchExclusion({
          toolName: 'jira.create_issue',
          reason: { rule: 'external_policy', notApprovable: 'shared_sources' },
        } as never),
      ).to.equal('external_policy');
    });

    it('this Node names approval_not_approvable, so a worker sends the reason only to a Node that reads it', () => {
      expect(APPROVAL_NOT_APPROVABLE_FEATURE).to.equal('approval_not_approvable');
      expect(NODE_CAPABILITIES.features).to.include(APPROVAL_NOT_APPROVABLE_FEATURE);
    });
  });

  describe('the card’s authority read', () => {
    it('names the asks approving cannot make run for the asker, with why and nothing else', async () => {
      const { service, scope } = world();
      const authority = await service.authority(scope('u-asker'), 'run-1');
      expect(authority).to.deep.include({ approve: true, deny: true, edit: true });
      expect(authority.notApprovable).to.deep.equal({ [BLOCKED]: 'shared_sources' });
      expect(JSON.stringify(authority)).not.to.match(/jira|Q3|rec-|priya|u-colleague/);
    });

    it('a one-person chat, or every source open to everyone: no ask is named and the card is as before', async () => {
      const plain = [event('turn.started', { turn: 1 }), ...ask(FREE, 'c2')];
      const { service, scope } = world(plain);
      const authority = await service.authority(scope('u-asker'), 'run-1');
      expect(authority).to.not.have.property('notApprovable');
      expect(authority).to.deep.include({ approve: true, deny: true });
    });

    it('a viewer who may not approve gets no map (their card offers nothing to approve)', async () => {
      const { service, scope, executions } = world();
      const viewer = await service.authority(scope('u-colleague'), 'run-1');
      expect(viewer.approve).to.equal(false);
      expect(viewer).to.not.have.property('notApprovable');
      expect(executions.notApprovableAsks.called).to.equal(false);
    });

    it('is read afresh each time: after the ask is decided, or once the journal changes, the map follows', async () => {
      const { service, scope, current } = world();
      expect((await service.authority(scope('u-asker'), 'run-1')).notApprovable).to.deep.equal({
        [BLOCKED]: 'shared_sources',
      });
      current.events = [...journal(), resolved(BLOCKED, 'denied')];
      expect(await service.authority(scope('u-asker'), 'run-1')).to.not.have.property('notApprovable');
    });
  });

  describe('the decision route', () => {
    it('refuses an approval with APPROVAL_NOT_POSSIBLE (409), before anything is resolved, and logs no source', async () => {
      const { service, resolve, warn, logger, decide } = world();
      const refused = await refusal(service.decide(decide()));
      expect(refused).to.be.instanceOf(HarnessConflictError);
      expect(refused.code).to.equal('APPROVAL_NOT_POSSIBLE');
      expect(refused.message).to.equal(APPROVAL_NOT_POSSIBLE_MESSAGE);
      expect(resolve.called).to.equal(false);
      const logged = warn.getCalls().map((call) => JSON.stringify(call.args));
      expect(logged.some((line) => line.includes('APPROVAL_NOT_POSSIBLE'))).to.equal(true);
      assertNotLogged(logger, SOURCE_TITLE, 'rec-9', PERSON, FIRST_NAME, LAST_NAME);
      const answered = transportError(refused);
      expect(answered).to.include({ statusCode: 409 });
      expect(String((answered as { code?: unknown }).code)).to.contain('APPROVAL_NOT_POSSIBLE');
      expect(ERROR_CODES).to.have.property('APPROVAL_NOT_POSSIBLE');
    });

    it('the message names no source and no person', () => {
      expect(APPROVAL_NOT_POSSIBLE_MESSAGE).to.equal(
        "This chat is shared, and this answer used sources not everyone here can open, so the action can't run here",
      );
    });

    it('refuses it edited, for the conversation, remembered, or in a batch with an ask that may run', async () => {
      const { service, resolve, decide } = world();
      const edited = await refusal(service.decide(decide({ edits: { summary: 'Other' } })));
      expect(edited.code).to.equal('APPROVAL_NOT_POSSIBLE');
      const conversation = await refusal(service.decide(decide({ scope: 'conversation' })));
      expect(conversation.code).to.equal('APPROVAL_NOT_POSSIBLE');
      const { interactionId: _one, ...rest } = decide();
      _one;
      const batch = await refusal(service.decideAll({ ...rest, interactionIds: [FREE, BLOCKED] }));
      expect(batch.code).to.equal('APPROVAL_NOT_POSSIBLE');
      expect(resolve.called).to.equal(false);
    });

    it('an approver outside the chat is refused the same way', async () => {
      const { service, resolve, decide } = world();
      const refused = await refusal(service.decide(decide({ actorId: 'u-approver' })));
      expect(refused.code).to.equal('APPROVAL_NOT_POSSIBLE');
      expect(resolve.called).to.equal(false);
    });

    it('a denial still ends the ask, and the other ask is approved as before', async () => {
      const { service, resolve, decide } = world();
      await service.decide(decide({ decision: 'denied', idempotencyKey: 'k-deny' }));
      expect(resolve.firstCall.args[0]).to.include({ interactionId: BLOCKED, decision: 'denied' });
      await service.decide(decide({ interactionId: FREE, idempotencyKey: 'k-free' }));
      expect(resolve.secondCall.args[0]).to.include({ interactionId: FREE, decision: 'approved' });
    });

    it('never trusts what the card was told: an ask that read as approvable is refused once the journal says otherwise', async () => {
      const plain = [event('turn.started', { turn: 1 }), ...ask(FREE, 'c2')];
      const { service, scope, decide, current, resolve } = world(plain);
      expect(await service.authority(scope('u-asker'), 'run-1')).to.not.have.property('notApprovable');
      // The run was resumed and asked again, after a member who cannot open its sources joined the chat.
      current.events = [...plain, resolved(FREE, 'expired'), ...ask(BLOCKED, 'c3', 'shared_sources')];
      const refused = await refusal(service.decide(decide()));
      expect(refused.code).to.equal('APPROVAL_NOT_POSSIBLE');
      expect(resolve.called).to.equal(false);
    });

    it('and the reverse: a card told it could not be approved does not refuse an ask the journal no longer holds so', async () => {
      const { service, scope, decide, current, resolve } = world();
      expect((await service.authority(scope('u-asker'), 'run-1')).notApprovable).to.have.property(BLOCKED);
      current.events = [event('turn.started', { turn: 1 }), ...ask(BLOCKED, 'c1')];
      await service.decide(decide());
      expect(resolve.firstCall.args[0]).to.include({ interactionId: BLOCKED, decision: 'approved' });
    });
  });

  describe('the approvals queue', () => {
    it('offers it to nobody to approve, keeps Deny, and keeps the reason code even where the arguments are hidden', async () => {
      const { queue } = world();
      for (const viewer of ['u-asker', 'u-approver', 'u-admin']) {
        const items = await queue.pending({ orgId: ORG, actorId: viewer, limit: 50 });
        const blocked = items.find((item) => item.interactionId === BLOCKED);
        const free = items.find((item) => item.interactionId === FREE);
        expect(blocked?.authority, viewer).to.deep.equal({ approve: false, deny: true });
        expect(blocked?.reason?.notApprovable, viewer).to.equal('shared_sources');
        expect(free?.reason?.notApprovable, viewer).to.equal(undefined);
        if (viewer !== 'u-admin') expect(free?.authority.approve, viewer).to.equal(true);
      }
    });
  });
});
