/** Chat clean-up: deleted sessions are dated, listed for revocation and purge (never one an erasure owns), and their attachments found. */
import { expect } from 'chai';
import type { NewMessage, NewSession } from '../../../../src/libs/repositories/conversation';
import { createDeletedAtBackfillTask } from '../../../../src/modules/enterprise_search/lifecycle/janitor-tasks';
import { contract, describeStores, runTask } from './stores';
import { forEnumeratedOrg } from '../../../../src/libs/context/orgContext';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { setNotificationRepository } from '../../../../src/libs/repositories/notification';
import { MongoNotificationRepository } from '../../../../src/libs/repositories/notification/mongo';
import { PgNotificationRepository } from '../../../../src/libs/repositories/notification/pg';
import { HarnessConversationEraser } from '../../../../src/libs/repositories/agent-harness/conversation-eraser/mongo';
import { PgHarnessConversationEraser } from '../../../../src/libs/repositories/agent-harness/conversation-eraser/pg';
import { FakeChatAttachments } from '../../../modules/agent-harness/support/chat-attachments';

const FAR = Number.MAX_SAFE_INTEGER;
const userMsg = (extra: Partial<NewMessage> = {}): NewMessage => ({ messageType: 'user_query', content: 'q', ...extra });

describeStores('conversation clean-up', (s) => {
  const { conversation: repo } = s.repos;
  const open = (org: string, user: string, over: Partial<NewSession> = {}, first = userMsg()) =>
    repo.openSession(
      { orgId: org, userId: user, initiator: user, title: 'chat', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', ...over },
      first,
    );
  const mine = async (org: string, rows: Promise<Array<{ orgId: string; id: string }>>) => (await rows).filter((r) => r.orgId === org).map((r) => r.id);
  const purgeable = (org: string, cutoff = FAR) => mine(org, repo.listPurgeable(cutoff, null, 10_000));
  const owed = (org: string) => mine(org, repo.listRevocationOwed(null, 10_000));
  /** The janitor's conversationDeletedAtBackfill task to the end. */
  const backfill = async (dryRun: boolean) => {
    const r = await runTask(s, createDeletedAtBackfillTask(), { dryRun });
    return { found: r.processed, updated: dryRun ? 0 : r.deleted };
  };

  /** A citation of the org and a bot answer naming the given citations. */
  const cite = async (org: string) =>
    (await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId: 'r', recordName: 'n', origin: 'o' } }]))[0]!._id;
  const answer = (...ids: string[]): NewMessage => ({ messageType: 'bot_response', content: 'a', citations: ids.map((citationId) => ({ citationId })) });
  const exists = async (org: string, id: string) => (await repo.getCitations([id], org)).length === 1;

  contract(s, 'a regenerate or an edit keeps a citation a fork still names, and the last drop removes it', async () => {
    const [org, user] = [s.newId(), s.newId()];
    const [shared, own] = [await cite(org), await cite(org)];
    const source = await open(org, user);
    const [sourceAnswer] = await repo.appendMessages(source._id, org, [answer(shared, own)]);
    // a fork made before forks copied their citations names the source's
    const fork = await open(org, user, { metadata: { forkedFromConversationId: source._id } } as Partial<NewSession>);
    const [forkAnswer] = await repo.appendMessages(fork._id, org, [answer(shared)]);
    expect(await repo.citationIdsInUse(org, [shared, own])).to.have.members([shared, own]);
    expect(await repo.citationIdsInUse(org, [shared, own], { exceptSession: source._id })).to.deep.equal([shared]);
    expect(await repo.citationIdsInUse(s.newId(), [shared])).to.deep.equal([]);
    await repo.replaceMessage(sourceAnswer!._id, org, answer());
    expect(await exists(org, shared), 'the fork still names it').to.equal(true);
    expect(await exists(org, own), 'no one names it any more').to.equal(false);
    await repo.deleteMessages([forkAnswer!._id], org, undefined, fork._id);
    expect(await exists(org, shared)).to.equal(false);
  });

  contract(s, 'discarding one of two sessions that name a citation (Compare siblings) keeps it until the other goes', async () => {
    const [org, user] = [s.newId(), s.newId()];
    const shared = await cite(org);
    const first = await open(org, user, {}, answer(shared));
    const second = await open(org, user, {}, answer(shared));
    await repo.discardSession(first._id, org);
    expect(await exists(org, shared)).to.equal(true);
    await repo.discardSession(second._id, org);
    expect(await exists(org, shared)).to.equal(false);
  });

  contract(s, 'erasing a deleted session keeps a citation a live session still names', async () => {
    const [org, user] = [s.newId(), s.newId()];
    const [shared, own] = [await cite(org), await cite(org)];
    const erased = await open(org, user, {}, answer(shared, own));
    const fork = await open(org, user, {}, answer(shared));
    await repo.softDelete(erased._id, { orgId: org, userId: user });
    setConversationRepository(s.plain.conversation);
    setNotificationRepository(s.kind === 'mongo' ? new MongoNotificationRepository() : new PgNotificationRepository());
    try {
      const eraser =
        s.kind === 'mongo'
          ? new HarnessConversationEraser(new FakeChatAttachments())
          : new PgHarnessConversationEraser(new FakeChatAttachments());
      // as the janitor runs it: the organisation bound
      expect(await forEnumeratedOrg(org, 'test.erase', () => eraser.erase(org, erased._id))).to.deep.include({ sessions: 1, citations: 1 });
    } finally {
      setConversationRepository();
      setNotificationRepository();
    }
    expect(await exists(org, shared), 'the live session still names it').to.equal(true);
    expect(await exists(org, own)).to.equal(false);
    expect((await repo.listMessages(fork._id, { orgId: org })).length).to.equal(1);
  });

  contract(s, 'the backfill task dates an undated delete with its last activity (the delete time), and only once', async () => {
    const [org, user] = [s.newId(), s.newId()];
    const a = await open(org, user, { lastActivityAt: 1_700_000_000_000 });
    await repo.softDelete(a._id, { orgId: org, userId: user });
    await s.raw.clearSession(org, a._id, ['deletedAt']);
    const at = (await s.raw.session(org, a._id)).lastActivityAt;
    expect(at, 'the delete set the last activity').to.be.greaterThan(1_700_000_000_000);
    expect((await backfill(true)).found).to.be.at.least(1);
    expect((await s.raw.session(org, a._id)).deletedAt).to.equal(null);
    expect((await backfill(false)).updated).to.be.at.least(1);
    expect((await s.raw.session(org, a._id)).deletedAt).to.equal(at);
    expect((await backfill(false)).updated).to.equal(0);
  });

  contract(s, 'the backfill task falls back to the last change when the session has no last activity', async () => {
    const [org, user] = [s.newId(), s.newId()];
    const a = await open(org, user);
    await repo.softDelete(a._id, { orgId: org, userId: user });
    await s.raw.clearSession(org, a._id, ['deletedAt', 'lastActivityAt']);
    const { updatedAt } = await s.raw.session(org, a._id);
    await backfill(false);
    expect((await s.raw.session(org, a._id)).deletedAt).to.equal(updatedAt);
  });

  contract(s, 'markEphemeral deletes the owner session at the epoch with nothing owed, and refuses another user', async () => {
    const [org, user] = [s.newId(), s.newId()];
    const a = await open(org, user);
    expect(await repo.markEphemeral(org, a._id, s.newId())).to.equal(false);
    expect(await repo.markEphemeral(s.newId(), a._id, user)).to.equal(false);
    expect(await repo.markEphemeral(org, a._id, user)).to.equal(true);
    expect(await purgeable(org, 0)).to.deep.equal([a._id]);
    expect(await owed(org)).to.deep.equal([]);
  });

  contract(s, 'listRevocationOwed and listPurgeable skip a session whose erasure was asked for', async () => {
    const [org, user, other] = [s.newId(), s.newId(), s.newId()];
    const [kept, erased] = [await open(org, user), await open(org, user)];
    for (const x of [kept, erased]) {
      await repo.setSharing({ kind: 'chat' }, x._id, { isShared: true, sharedWith: [{ userId: other, accessLevel: 'read' }] });
      await repo.softDelete(x._id, { orgId: org, userId: user });
    }
    expect(await repo.markDeletedForErasure(org, [erased._id], 100)).to.equal(1);
    expect(await purgeable(org)).to.deep.equal([kept._id]);
    expect(await owed(org)).to.deep.equal([kept._id]);
  });

  contract(s, 'a handover at or before handedOverBefore is listed again, with when it was handed over', async () => {
    const [org, user, other] = [s.newId(), s.newId(), s.newId()];
    const [kept, erased] = [await open(org, user), await open(org, user)];
    for (const x of [kept, erased]) {
      await repo.setSharing({ kind: 'chat' }, x._id, { isShared: true, sharedWith: [{ userId: other, accessLevel: 'read' }] });
      await repo.softDelete(x._id, { orgId: org, userId: user });
    }
    expect(await repo.markDeletedForErasure(org, [erased._id], 100)).to.equal(1);
    expect(await mine(org, repo.listPurgeable(FAR, null, 10_000, 99))).to.deep.equal([kept._id]);
    expect(await mine(org, repo.listRevocationOwed(null, 10_000, 99))).to.deep.equal([kept._id]);
    expect(await mine(org, repo.listPurgeable(FAR, null, 10_000, 100))).to.have.members([kept._id, erased._id]);
    expect(await mine(org, repo.listRevocationOwed(null, 10_000, 100))).to.have.members([kept._id, erased._id]);
    const rows = (await repo.listPurgeable(FAR, null, 10_000, 100)).filter((r) => r.orgId === org);
    expect(rows.find((r) => r.id === erased._id)?.erasureRequestedAt).to.equal(100);
    expect(rows.find((r) => r.id === kept._id)?.erasureRequestedAt).to.equal(undefined);
  });

  contract(s, 'softDeleteByOwner, ByProject and ByAgent date their deletes and touch nothing else', async () => {
    const [org, user, other] = [s.newId(), s.newId(), s.newId()];
    const project = s.newId();
    const owned = await open(org, user);
    const inProject = await open(org, other, { projectId: project, projectVisibility: 'private' });
    const agentChat = await open(org, other, { sessionType: 'agent', agentKey: 'ag1', conversationSource: 'agent_chat' } as Partial<NewSession>);
    const untouched = await open(org, other);
    const at = 1_000;
    expect(await repo.softDeleteByOwner(org, user, at)).to.equal(1);
    expect(await repo.softDeleteByProject(org, project, null)).to.equal(1);
    expect(await repo.softDeleteByAgent(org, 'ag1', null)).to.equal(1);
    expect(await repo.softDeleteByOwner(s.newId(), other, at)).to.equal(0);
    expect(await purgeable(org, at)).to.deep.equal([owned._id]);
    expect((await purgeable(org)).sort()).to.deep.equal([owned._id, inProject._id, agentChat._id].sort());
    expect(await purgeable(org)).to.not.include(untouched._id);
  });

  contract(
    s,
    'listSessionAttachmentRefs gives a record once, with the virtual record id any of its messages carries',
    async () => {
      const [org, user] = [s.newId(), s.newId()];
      const a = await open(org, user, {}, userMsg({ attachments: [{ recordId: 'r1' }, { recordId: 'r2', virtualRecordId: 'v2' }] }));
      await repo.appendMessages(a._id, org, [userMsg({ attachments: [{ recordId: 'r1', virtualRecordId: 'v1' }] })]);
      const refs = await repo.listSessionAttachmentRefs(org, a._id);
      expect([...refs].sort((x, y) => x.recordId.localeCompare(y.recordId))).to.deep.equal([
        { recordId: 'r1', virtualRecordId: 'v1' },
        { recordId: 'r2', virtualRecordId: 'v2' },
      ]);
    },
  );
});
