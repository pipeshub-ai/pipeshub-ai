/**
 * A removed person's conversations that are open to a project, on a real store: who has them afterwards, and whether the
 * files in them still open. The world removes the person as the user deletion does (the account with the chats, then the
 * projects), or as a purge does (projects first), and runs the erasure.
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
import { PrincipalDeletionService, passOnConversations, passOnWithProjects } from '../../../../src/modules/user_management/services/principal-deletion.service';
import { handOverProjects, planHandOver, transferProjects, withActiveHeir, withProjectsLeft } from '../../../../src/modules/user_management/services/user-lifecycle.service';

export interface HandOverWorld {
  org: string;
  /** Whether the call needs the org bound is the store's own affair. */
  inOrg: <T>(org: string, work: () => Promise<T>) => Promise<T>;
  user: (org: string, role?: 'admin' | 'member') => Promise<string>;
  /** Hands the conversations over and runs what the removal asked for to its end. */
  remove: (org: string, userId: string, by: string) => Promise<{ erased: number; transferred: number }>;
  otherOrg: string;
  /** The removal hands the chats over before the projects move (`removeWithPlan`). */
  projectsLast?: boolean;
}

/** Removes the account and hands its chats over in one transaction, as a delete does with what it plans to hand over. */
export async function removeWithPlan(
  { inOrg }: Pick<HandOverWorld, 'inOrg'>,
  service: PrincipalDeletionService,
  org: string,
  userId: string,
  by: string,
): Promise<{ erased: number; transferred: number }> {
  return inOrg(org, async () => {
    const chats = getConversationRepository();
    const before = (await chats.listOwnedForHandover(org, userId)).length;
    const removal = { onlyMember: true, onlyLive: true, ...(await planHandOver(org, userId, { actorUserId: by })) };
    expect(await service.handOverUser(org, userId, by, removal)).to.include({ _id: userId, isDeleted: true });
    const transferred = (await chats.listTakenFrom(org, userId, 100)).length;
    return { erased: before - transferred - (await chats.listOwnedForHandover(org, userId)).length, transferred };
  });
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
          holdRemoved: async () => user.purge ?? {},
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

  const { own, theirs, named, alone, aloneNamed, closed, ownerless } = await w.inOrg(org, async () => {
    const [ownProject, theirProject, aloneProject] = [await projectOf(leaving, [member]), await projectOf(owner, [member, leaving]), await projectOf(leaving, [])];
    const shared = await chatIn(undefined);
    await chats.setSharing({ kind: 'chat' }, shared.id, { isShared: true, sharedWith: [{ userId: member, accessLevel: 'read' }] });
    const aloneShared = await chatIn(aloneProject);
    await chats.setSharing({ kind: 'chat' }, aloneShared.id, { isShared: true, sharedWith: [{ userId: member, accessLevel: 'read' }] });
    return {
      aloneNamed: aloneShared,
      own: await chatIn(ownProject), theirs: await chatIn(theirProject), named: shared,
      alone: await chatIn(aloneProject), ownerless: await chatIn(await projectOf(gone, [member, leaving])), closed: await chatIn(theirProject, 'private'),
    };
  });
  await w.inOrg(org, () => getUserRepository().markDeleted(org, gone, { onlyLive: true }));
  for (const chat of [own, theirs, named, ownerless]) expect(await opens(chat, member), 'before').to.deep.equal(both(chat));

  // The person who removes them takes every project, and is not the oldest admin. A first try stops before the projects
  // move, and nothing it knew reaches the next one.
  const move = () => w.inOrg(org, () => transferProjects(org, leaving, heir));
  if (w.projectsLast) {
    expect(await w.remove(org, leaving, heir), 'all but the one in their own project').to.deep.equal({ erased: 2, transferred: 3 });
    expect(await opens(own, member), 'before the project follows').to.deep.equal(both(own));
  }
  const stopped = sinon.stub(projects, 'transferOwner').rejects(new Error('stopped'));
  try {
    const failed = await move().catch((error: Error) => error.message);
    expect(failed).to.equal('stopped');
  } finally {
    stopped.restore();
  }
  for (const chat of [own, theirs, named, ownerless]) expect(await opens(chat, member), 'after the first try').to.deep.equal(both(chat));
  await move();
  if (w.projectsLast) await w.inOrg(org, () => passOnConversations(org, leaving));
  expect(await opens(alone, heir), 'the project is theirs now, the chat in it is not').to.deep.equal([]);
  if (!w.projectsLast) expect(await w.remove(org, leaving, heir)).to.deep.equal({ erased: 2, transferred: 4 });

  for (const [chat, holder] of [[own, heir], [theirs, owner], [named, oldest], [aloneNamed, oldest]] as const) {
    expect((await w.inOrg(org, () => chats.findById(chat.id)))?.userId).to.equal(holder);
    expect(await opens(chat, holder), 'the new owner').to.deep.equal(both(chat));
    expect(await opens(chat, member), 'a reader').to.deep.equal(both(chat));
    expect(await opens(chat, stranger), 'never in it').to.deep.equal([]);
    expect(await opens(chat, member, w.otherOrg), 'another org').to.deep.equal([]);
  }
  expect(await opens(own, oldest), 'an admin who is not in the project').to.deep.equal([]);
  expect(await opens(aloneNamed, heir), 'the project is theirs, a chat shared by name in it is not').to.deep.equal([]);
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

/**
 * A chat shared by name in a project of the person's alone, which nothing planned to hand over: a removal that planned
 * before the project was made, and an account whose chats pass on long after. The chat is private once it has passed on,
 * so it stays with the people it was shared with when the project goes to someone else.
 */
export async function expectSharedChatStaysWithItsPeople(w: Omit<HandOverWorld, 'remove'>, service: PrincipalDeletionService): Promise<void> {
  const { org } = w;
  const [oldest, heir, member] = [await w.user(org, 'admin'), await w.user(org, 'admin'), await w.user(org)];
  const [chats, projects, users] = [getConversationRepository(), getProjectRepository(), getUserRepository()];
  const env = sinon.stub(process, 'env').value({ ...process.env, REPLICA_SET_AVAILABLE: 'true', PIPESHUB_HARDENED: 'true' });
  try {
    for (const later of [false, true]) {
      const leaving = await w.user(org);
      const attached = randomUUID();
      const { projectId, chatId } = await w.inOrg(org, async () => {
        const project = await projects.create(org, leaving, { name: 'p', tools: [] });
        const chat = await chats.openSession(
          { orgId: org, userId: leaving, initiator: leaving, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', projectId: project._id, projectVisibility: 'project' },
          { messageType: 'user_query', content: 'hi', attachments: [{ recordId: attached, recordName: 'f' }], createdAt: new Date(), updatedAt: new Date() },
        );
        await chats.setSharing({ kind: 'chat' }, chat._id, { isShared: true, sharedWith: [{ userId: member, accessLevel: 'read' }] });
        return { projectId: project._id, chatId: chat._id };
      });
      const opens = (readerId: string, orgId = org) =>
        w.inOrg(orgId, async () => (await filesReadableThroughChats(
          new DefaultConversationGuards({ projects: {} } as never), orgId, { readerId, teamIds: [], files: [{ recordId: attached, ownerId: leaving }] },
        )).readable);

      const removal = { onlyLive: true, heirUserId: heir, handedOverProjects: [], heirProjectRoles: [] };
      await w.inOrg(org, async () => {
        if (later) {
          await users.markDeleted(org, leaving, removal);
          await passOnConversations(org, leaving, () => service);
        } else await service.handOverUser(org, leaving, heir, removal);
      });
      const passed = await w.inOrg(org, () => chats.findLive({ kind: 'chat' }, chatId, org));
      expect([passed?.userId, passed?.projectVisibility], later ? 'long after' : 'with the removal').to.deep.equal([oldest, 'private']);

      await w.inOrg(org, async () => {
        const removed = (await users.getAny(org, leaving))!;
        await handOverProjects(await withActiveHeir(await withProjectsLeft(removed), true), true);
      });
      expect((await w.inOrg(org, () => projects.getLive(projectId)))?.userId, 'the project goes to the heir').to.equal(heir);
      for (const id of [oldest, member]) expect(await opens(id)).to.deep.equal([attached]);
      expect(await opens(heir)).to.deep.equal([]);
      expect(await opens(member, w.otherOrg), 'another org').to.deep.equal([]);
    }
  } finally {
    env.restore();
  }
}

/** The erasure of an account starts on its real row, as the store's own login: what a repeated delete added since the page was read stays. */
export async function expectErasureStartsFromWhatIsStored(w: Omit<HandOverWorld, 'remove'>): Promise<void> {
  const { org } = w;
  const [heir, leaving] = [await w.user(org, 'admin'), await w.user(org)];
  const users = getUserRepository();
  const removed = (await w.inOrg(org, () => users.markDeleted(org, leaving, { onlyLive: true, heirUserId: heir, handedOverProjects: ['p1'], heirProjectRoles: [] })))!;
  const added = { heirUserId: heir, handedOverProjects: ['p1', 'p2'], heirProjectRoles: [{ projectId: 'p2', role: 'editor' as const }] };
  const events: Event[] = [];
  const env = sinon.stub(process, 'env').value({ ...process.env, REPLICA_SET_AVAILABLE: 'true', USER_PURGE_GRACE_SECONDS: '0' });
  try {
    const now = new Date(Date.now() + 60_000);
    const { failed } = await createUserPurgeTask(
      { get: async () => null, delete: async () => undefined },
      {
        orgs: async () => [org],
        heirOf: async () => {
          expect(await users.setPurgeState(org, leaving, new Date(removed.deletedAt!), added)).to.equal(true);
          return heir;
        },
        appendEvent: async (event) => void events.push(event),
        projectCollections: async () => ({}),
        hooks: { eligible: () => true, deleteCredential: async () => undefined, afterPurge: async () => undefined },
      },
    ).runBatch({
      settings: resolveDataRetention({}, {}), now, cursor: {}, task: { enabled: true, dryRun: false },
      attempts: new AttemptLedger({}, now.getTime()), logger: { info() {}, warn() {}, error() {}, debug() {} },
    } as unknown as JanitorContext);
    expect([failed, events.length]).to.deep.equal([0, 1]);
    expect((await w.inOrg(org, () => users.getAny(org, leaving)))?.purge).to.deep.equal({ ...added, requestedAt: now.getTime(), attempts: 1 });
  } finally {
    env.restore();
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

/**
 * A removal whose heir is an admin no longer when the projects move: the next delete chooses another admin, and a
 * conversation in a shared project goes with the project, to whoever gets it, and not to the first one.
 */
export async function expectChatsFollowTheirProject(
  w: Omit<HandOverWorld, 'remove'>,
  service: PrincipalDeletionService,
): Promise<void> {
  const { org } = w;
  const [first, second] = [await w.user(org, 'admin'), await w.user(org, 'admin')];
  const [leaving, member, back, pair] = [await w.user(org), await w.user(org), await w.user(org), await w.user(org)];
  const attached = randomUUID();
  const [chats, projects, users] = [getConversationRepository(), getProjectRepository(), getUserRepository()];
  const seed = (userId: string, reader: string | null = member) =>
    w.inOrg(org, async () => {
      const { _id: projectId } = await projects.create(org, userId, { name: 'p', tools: [] });
      if (reader) await projects.upsertMembers(projectId, [{ principalId: reader, principalType: 'user', role: 'viewer' }], userId);
      const { _id: chatId } = await chats.openSession(
        { orgId: org, userId, initiator: userId, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat', projectId, projectVisibility: 'project' },
        { messageType: 'user_query', content: 'hi', attachments: [{ recordId: attached, recordName: 'f' }], createdAt: new Date(), updatedAt: new Date() },
      );
      return { projectId, chatId };
    });
  const owners = ({ projectId, chatId }: { projectId: string; chatId: string }) =>
    w.inOrg(org, async () => [(await projects.getLive(projectId))?.userId, (await chats.findLive({ kind: 'chat' }, chatId, org))?.userId]);
  /** What a delete does after the removal, up to the conversations. */
  const moveProjects = async (userId: string): Promise<UserDto> => {
    const removed = (await users.getAny(org, userId))!;
    await handOverProjects(await withActiveHeir(await withProjectsLeft(removed), true), true);
    return removed;
  };
  // As where a delete erases, on a store with transactions.
  const env = sinon.stub(process, 'env').value({ ...process.env, REPLICA_SET_AVAILABLE: 'true', PIPESHUB_HARDENED: 'true' });
  try {
    const theirs = await seed(leaving);
    await removeWithPlan(w, service, org, leaving, first);
    expect(await owners(theirs), 'both wait for the move').to.deep.equal([leaving, leaving]);
    await w.inOrg(org, () => users.setRole(org, first, 'member'));
    await w.inOrg(org, async () => passOnWithProjects(await moveProjects(leaving), service));
    expect(await owners(theirs), 'both to the next admin').to.deep.equal([second, second]);

    // Shared with the heir alone: only they can open the project after the move, and the conversation is theirs too.
    const ofTwo = await seed(pair, second);
    await removeWithPlan(w, service, org, pair, second);
    await w.inOrg(org, async () => passOnWithProjects(await moveProjects(pair), service));
    await w.inOrg(org, () => eraseOwnChats(org, pair, new Date()));
    expect(await owners(ofTwo)).to.deep.equal([second, second]);
    const opens = (readerId: string, orgId = org) =>
      w.inOrg(orgId, async () => (await filesReadableThroughChats(
        new DefaultConversationGuards({ projects: {} } as never), orgId, { readerId, teamIds: [], files: [{ recordId: attached, ownerId: pair }] },
      )).readable);
    expect(await opens(second)).to.deep.equal([attached]);
    for (const id of [first, member]) expect(await opens(id), 'not in the project').to.deep.equal([]);
    expect(await opens(second, w.otherOrg), 'another org').to.deep.equal([]);

    // Shared with the first heir alone, who is an admin no longer: the conversation goes to whoever has the project.
    for (const moved of [false, true]) {
      const [third, going] = [await w.user(org, 'admin'), await w.user(org)];
      const theirOnly = await seed(going, third);
      await removeWithPlan(w, service, org, going, third);
      if (moved) await w.inOrg(org, () => moveProjects(going));
      await w.inOrg(org, () => users.setRole(org, third, 'member'));
      await w.inOrg(org, async () => passOnWithProjects(await moveProjects(going), service));
      const holder = moved ? third : second;
      expect(await owners(theirOnly), moved ? 'the first heir got it before' : 'the next admin').to.deep.equal([holder, holder]);
    }

    // The project moved, the conversations did not, and nobody deletes again: the purge passes them on.
    const once = await w.user(org);
    const waiting = await seed(once, second);
    await removeWithPlan(w, service, org, once, second);
    await w.inOrg(org, () => moveProjects(once));
    expect(await owners(waiting)).to.deep.equal([second, once]);
    await w.inOrg(org, () => eraseOwnChats(org, once, new Date()));
    expect(await owners(waiting), 'by the purge').to.deep.equal([second, second]);

    // The person's alone, handed over before its chats were made private: no role is kept, and its chat stays closed to the heir.
    const alone = await w.user(org);
    const ofOne = await seed(alone, null);
    await w.inOrg(org, async () => {
      const purge = { heirUserId: second, handedOverProjects: [ofOne.projectId], heirProjectRoles: [] };
      const removed = (await users.markDeleted(org, alone, { onlyLive: true, ...purge }))!;
      await projects.transferOwner(org, alone, second);
      await passOnWithProjects(removed, service);
      await eraseOwnChats(org, alone, new Date());
    });
    expect(await owners(ofOne), 'not handed over').to.deep.equal([second, alone]);

    // Restored between the move of the project and that of the conversation: it stays theirs.
    const kept = await seed(back);
    await removeWithPlan(w, service, org, back, second);
    await w.inOrg(org, async () => {
      const removed = await moveProjects(back);
      expect(await users.noteClosed(org, await users.prepareReturn(org, [back])), 'closed for the graph').to.equal(true);
      expect((await users.restoreByEmails(org, [removed.email!])).map((user) => user._id)).to.deep.equal([back]);
      await passOnWithProjects(removed, service);
    });
    expect(await owners(kept)).to.deep.equal([second, back]);
  } finally {
    env.restore();
  }
}
