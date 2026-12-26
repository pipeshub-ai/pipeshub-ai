/**
 * A removed person's conversations that are open to a project, on a real store: who has them afterwards, and whether the
 * files in them still open. The world removes the person as the user deletion does (projects first) and runs the erasure.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { randomUUID } from 'node:crypto';
import { getConversationRepository } from '../../../../src/libs/repositories/conversation';
import { createPrincipalErasureJobs } from '../../../../src/libs/repositories/agent-harness/principal-erasure';
import { createWorkspaceRepository } from '../../../../src/libs/repositories/agent-harness/workspace';
import { getProjectRepository } from '../../../../src/libs/repositories/project';
import { DefaultConversationGuards } from '../../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards';
import { filesReadableThroughChats } from '../../../../src/modules/enterprise_search/services/conversation/sharing/readable-chat-files';
import { getUserRepository } from '../../../../src/libs/repositories/user';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import type { UserDto } from '../../../../src/libs/repositories/user';
import type { Tx } from '../../../../src/libs/repositories/uow';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { createUserPurgeTask, eraseOwnChats, purgeResultKey } from '../../../../src/modules/user_management/janitor/user-purge.task';
import type { Event } from '../../../../src/modules/user_management/services/entity_events.service';
import { passOnConversations } from '../../../../src/modules/user_management/services/principal-deletion.service';
import { transferProjects } from '../../../../src/modules/user_management/services/user-lifecycle.service';

export interface HandOverWorld {
  org: string;
  /** Whether the call needs the org bound is the store's own affair. */
  inOrg: <T>(org: string, work: () => Promise<T>) => Promise<T>;
  user: (org: string, role?: 'admin' | 'member') => Promise<string>;
  /** Hands the conversations over and runs what the removal asked for to its end. */
  remove: (org: string, userId: string, by: string) => Promise<{ erased: number; transferred: number }>;
  otherOrg: string;
}

/**
 * The purge of an account whose removal handed nothing over (a delete that does not erase): the store's own chats, the
 * account row stubbed, its documents erased for real. The first run cannot read the projects, so it must change nothing, and the next one finishes.
 */
export async function purgeAccount(
  { inOrg }: Pick<HandOverWorld, 'inOrg'>,
  org: string,
  userId: string,
  heir: string,
  { deleteData = false, left = 1 } = {},
): Promise<{ erased: number; transferred: number }> {
  const answers = new Map<string, string>();
  const deletedAt = new Date(Date.now() - 40 * 24 * 3_600_000);
  let user = { _id: userId, orgId: org, email: 'leaving@example.com', isDeleted: true, deletedAt, purge: { heirUserId: heir, ...(deleteData ? { deleteData } : {}) } } as UserDto;
  const events: Event[] = [];
  const task = createUserPurgeTask(
    { get: async <T>(key: string) => (answers.get(key) ?? null) as T | null, delete: async (key: string) => void answers.delete(key) },
    {
      orgs: async () => [org],
      heirOf: async () => heir,
      appendEvent: async (event) => void events.push(event),
      unitOfWork: () => ({ run: (work: (tx: Tx) => Promise<unknown>) => work({} as Tx) }) as never,
      users: () =>
        ({
          stampDeletedAt: async () => 0,
          listPurgeDue: async () => [user],
          getAny: async () => user,
          setPurgeState: async (_org: string, _user: string, _at: Date, purge: UserDto['purge'] | null) => {
            user = { ...user, purge: purge ?? undefined };
            return true;
          },
          hardDeleteIfStillDeleted: async () => true,
        }) as never,
      hooks: { eligible: () => true, deleteCredential: async () => undefined, afterPurge: async () => undefined },
    },
  );
  const run = async (): Promise<number> =>
    (
      await task.runBatch({
        settings: resolveDataRetention({}, {}), now: new Date(), cursor: {}, task: { enabled: true, dryRun: false },
        attempts: new AttemptLedger({}, Date.now()), logger: { info() {}, warn() {}, error() {}, debug() {} },
      } as unknown as JanitorContext)
    ).failed;
  const live = () => inOrg(org, async () => (await getConversationRepository().listOwnedForHandover(org, userId)).length);

  // Both stores of this suite have transactions, as an install that runs the purge with workspaces does.
  const env = sinon.stub(process, 'env').value({ ...process.env, REPLICA_SET_AVAILABLE: 'true' });
  try {
    return await purge();
  } finally {
    env.restore();
  }

  async function purge(): Promise<{ erased: number; transferred: number }> {
    const before = await live();
    const readable = sinon.stub(getProjectRepository(), 'getLive').rejects(new Error('no answer'));
    try {
      expect(await run(), 'a read without an answer').to.equal(1);
    } finally {
      readable.restore();
    }
    expect([await live(), events.length], 'nothing handed over, asked for or erased').to.deep.equal([before, 0]);

    expect(await run()).to.equal(0);
    const taken = await inOrg(org, () => getConversationRepository().listTakenFrom(org, userId, 100));
    const { passedOnChats } = events[0]!.payload as { passedOnChats: string[] };
    expect(passedOnChats, 'the files made in these stay').to.include.members(taken);
    expect(passedOnChats, 'and in the ones without a receiver').to.have.length(taken.length + left);
    const kept = await live();
    answers.set(purgeResultKey(org, userId), JSON.stringify({ state: 'done', counts: {} }));
    expect(await run()).to.equal(0);
    return { erased: kept - (await live()), transferred: taken.length };
  }
}

export async function expectProjectChatsPassOn(w: HandOverWorld): Promise<void> {
  const { org } = w;
  const oldest = await w.user(org, 'admin');
  const heir = await w.user(org, 'admin');
  const [leaving, member, owner, stranger, gone] = [await w.user(org), await w.user(org), await w.user(org), await w.user(org), await w.user(org)];
  const chats = getConversationRepository();
  const projects = getProjectRepository();

  const projectOf = async (userId: string, members: string[]): Promise<string> => {
    const project = await projects.create(org, userId, { name: 'p', tools: [] });
    if (members.length)
      await projects.upsertMembers(project._id, members.map((principalId) => ({ principalId, principalType: 'user' as const, role: 'viewer' as const })), userId);
    return project._id;
  };
  /** The person's chat with an attached file, and the id of a file made in it. */
  const chatIn = async (projectId: string | undefined, projectVisibility: 'private' | 'project' = 'project') => {
    const [attached, made] = [randomUUID(), randomUUID()];
    const { _id: id } = await chats.openSession(
      {
        orgId: org, userId: leaving, initiator: leaving, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat',
        ...(projectId ? { projectId, projectVisibility } : {}),
      },
      { messageType: 'user_query', content: 'hi', attachments: [{ recordId: attached, recordName: 'f' }], createdAt: new Date(), updatedAt: new Date() },
    );
    return { id, attached, made };
  };
  type Chat = Awaited<ReturnType<typeof chatIn>>;
  /** Which of the chat's two files the reader may open, the files being the removed person's. */
  const opens = async (chat: Chat, readerId: string, orgId = org): Promise<string[]> =>
    w.inOrg(orgId, async () => {
      const files = [
        { recordId: chat.attached, ownerId: leaving },
        { recordId: chat.made, ownerId: leaving, conversationId: chat.id },
      ];
      const { readable } = await filesReadableThroughChats(new DefaultConversationGuards({ projects: {} } as never), orgId, { readerId, teamIds: [], files });
      return [chat.attached, chat.made].filter((id) => readable.includes(id));
    });
  const both = (chat: Chat) => [chat.attached, chat.made];

  const { own, theirs, named, alone, closed, ownerless } = await w.inOrg(org, async () => {
    const [ownProject, theirProject, aloneProject] = [await projectOf(leaving, [member]), await projectOf(owner, [member, leaving]), await projectOf(leaving, [])];
    const shared = await chatIn(undefined);
    await chats.setSharing({ kind: 'chat' }, shared.id, { isShared: true, sharedWith: [{ userId: member, accessLevel: 'read' }] });
    return {
      own: await chatIn(ownProject), theirs: await chatIn(theirProject), named: shared,
      alone: await chatIn(aloneProject), ownerless: await chatIn(await projectOf(gone, [member, leaving])), closed: await chatIn(theirProject, 'private'),
    };
  });
  await w.inOrg(org, () => getUserRepository().markDeleted(org, gone, { onlyLive: true }));
  for (const chat of [own, theirs, named, ownerless]) expect(await opens(chat, member), 'before').to.deep.equal(both(chat));

  // The person who removes them takes every project, and is not the oldest admin. A first try stops before the projects
  // move, and nothing it knew reaches the next one.
  const stopped = sinon.stub(projects, 'transferOwner').rejects(new Error('stopped'));
  try {
    const failed = await w.inOrg(org, () => transferProjects(org, leaving, heir)).catch((error: Error) => error.message);
    expect(failed).to.equal('stopped');
  } finally {
    stopped.restore();
  }
  for (const chat of [own, theirs, named, ownerless]) expect(await opens(chat, member), 'after the first try').to.deep.equal(both(chat));
  await w.inOrg(org, () => transferProjects(org, leaving, heir));
  expect(await opens(alone, heir), 'the project is theirs now, the chat in it is not').to.deep.equal([]);
  expect(await w.remove(org, leaving, heir)).to.deep.equal({ erased: 2, transferred: 3 });

  for (const [chat, holder] of [[own, heir], [theirs, owner], [named, oldest]] as const) {
    expect((await w.inOrg(org, () => chats.findById(chat.id)))?.userId).to.equal(holder);
    expect(await opens(chat, holder), 'the new owner').to.deep.equal(both(chat));
    expect(await opens(chat, member), 'a reader').to.deep.equal(both(chat));
    expect(await opens(chat, stranger), 'never in it').to.deep.equal([]);
    expect(await opens(chat, member, w.otherOrg), 'another org').to.deep.equal([]);
  }
  expect(await opens(own, oldest), 'an admin who is not in the project').to.deep.equal([]);
  // Its project has no owner: it stays, also when the person's account is erased, for the project's people alone.
  expect(await w.inOrg(org, () => passOnConversations(org, leaving)), 'nothing more to hand over').to.deep.equal([ownerless.id]);
  await w.inOrg(org, () => eraseOwnChats(org, leaving, new Date()));
  expect((await w.inOrg(org, () => chats.findLive({ kind: 'chat' }, ownerless.id, org)))?.userId).to.equal(leaving);
  expect(await opens(ownerless, member)).to.deep.equal(both(ownerless));
  for (const reader of [heir, oldest, owner, stranger]) expect(await opens(ownerless, reader), 'not in the project').to.deep.equal([]);
  expect(await opens(ownerless, member, w.otherOrg), 'another org').to.deep.equal([]);
  for (const chat of [alone, closed]) {
    for (const reader of [member, heir, owner, oldest]) expect(await opens(chat, reader), 'nobody else could open it').to.deep.equal([]);
  }
}

/** Projects handed over before their chats were made private: nothing tells whose they were alone, so no chat moves or goes. */
export async function expectUnknownProjectChatsStay(w: Omit<HandOverWorld, 'remove'>): Promise<void> {
  const { org } = w;
  const [heir, leaving] = [await w.user(org, 'admin'), await w.user(org)];
  const chats = getConversationRepository();
  const id = await w.inOrg(org, async () => {
    const project = await getProjectRepository().create(org, leaving, { name: 'p', tools: [] });
    const { _id } = await chats.openSession(
      { orgId: org, userId: leaving, initiator: leaving, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', projectId: project._id, projectVisibility: 'project' },
      { messageType: 'user_query', content: 'hi', createdAt: new Date(), updatedAt: new Date() },
    );
    await getProjectRepository().transferOwner(org, leaving, heir);
    return _id;
  });
  expect(await w.inOrg(org, () => passOnConversations(org, leaving))).to.deep.equal([id]);
  await w.inOrg(org, () => eraseOwnChats(org, leaving, new Date()));
  const kept = await w.inOrg(org, () => chats.findLive({ kind: 'chat' }, id, org));
  expect(kept?.userId, 'not handed over').to.equal(leaving);
}

/**
 * An account removed with its data, at its purge: the projects nobody else can open are deleted with the chats in them,
 * but for a chat that was shared with named people, which its new owner and they keep, outside any project.
 */
export async function expectSharedChatOutlivesItsProject(w: Omit<HandOverWorld, 'remove'>): Promise<void> {
  const { org } = w;
  const [admin, leaving, reader, stranger] = [await w.user(org, 'admin'), await w.user(org), await w.user(org), await w.user(org)];
  const chats = getConversationRepository();
  const [attached, made] = [randomUUID(), randomUUID()];
  const { project, shared, alone } = await w.inOrg(org, async () => {
    const { _id: projectId } = await getProjectRepository().create(org, leaving, { name: 'p', tools: [] });
    const chat = async (): Promise<string> =>
      (
        await chats.openSession(
          { orgId: org, userId: leaving, initiator: leaving, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', projectId, projectVisibility: 'project' },
          { messageType: 'user_query', content: 'hi', attachments: [{ recordId: attached, recordName: 'f' }], createdAt: new Date(), updatedAt: new Date() },
        )
      )._id;
    const ids = { project: projectId, shared: await chat(), alone: await chat() };
    await chats.setSharing({ kind: 'chat' }, ids.shared, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
    return ids;
  });

  await purgeAccount(w, org, leaving, admin, { deleteData: true, left: 0 });

  const live = (id: string) => w.inOrg(org, () => chats.findLive({ kind: 'chat' }, id, org));
  expect(await w.inOrg(org, () => getProjectRepository().getLive(project)), 'the project is gone').to.equal(null);
  expect(await live(alone), 'and what nobody else could open').to.equal(null);
  const kept = await live(shared);
  expect(kept?.userId).to.equal(admin);
  expect(kept?.projectId ?? null).to.equal(null);
  // What the removed person's runs wrote stays out of the new owner's reach until the job empties it.
  const root = await w.inOrg(org, () => createWorkspaceRepository().head(org, `ws:${shared}`));
  expect(root).to.deep.include({ retired: true, principal: admin });
  const job = (await w.inOrg(org, () => createPrincipalErasureJobs().due(Number.MAX_SAFE_INTEGER, 100))).find((j) => j.orgId === org);
  expect(job).to.deep.include({ kind: 'user', userId: leaving, transfers: [{ sessionId: shared, to: admin }], chatsOnly: true });
  expect((kept?.sharedWith ?? []).map((m) => m.userId), 'no more readers than before').to.deep.equal([reader]);
  const opens = (readerId: string, orgId = org) =>
    w.inOrg(orgId, async () => {
      const files = [{ recordId: attached, ownerId: leaving }, { recordId: made, ownerId: leaving, conversationId: shared }];
      return (await filesReadableThroughChats(new DefaultConversationGuards({ projects: {} } as never), orgId, { readerId, teamIds: [], files })).readable;
    });
  for (const id of [admin, reader]) expect(await opens(id)).to.have.members([attached, made]);
  expect(await opens(stranger)).to.deep.equal([]);
  expect(await opens(reader, w.otherOrg), 'another org').to.deep.equal([]);
}
