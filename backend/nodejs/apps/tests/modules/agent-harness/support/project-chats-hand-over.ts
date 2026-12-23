/**
 * A removed person's conversations that are open to a project, on a real store: who has them afterwards, and whether the
 * files in them still open. The world removes the person as the user deletion does (projects first) and runs the erasure.
 */
import { expect } from 'chai';
import { randomUUID } from 'node:crypto';
import { getConversationRepository } from '../../../../src/libs/repositories/conversation';
import { getProjectRepository } from '../../../../src/libs/repositories/project';
import { DefaultConversationGuards } from '../../../../src/modules/enterprise_search/services/conversation/http/default-conversation-guards';
import { filesReadableThroughChats } from '../../../../src/modules/enterprise_search/services/conversation/sharing/readable-chat-files';
import { getUserRepository } from '../../../../src/libs/repositories/user';
import { conversationsLeftBehind } from '../../../../src/modules/user_management/services/principal-deletion.service';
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

  // The person who removes them takes the projects somebody else can open, and is not the oldest admin.
  const shared = await w.inOrg(org, async () => (await projects.list(org, leaving, { scope: 'mine', includeArchived: true, teamIds: [], skip: 0, limit: 10 })).rows.filter((p) => p.members.length > 0).map((p) => p._id));
  await w.inOrg(org, () => transferProjects(org, leaving, heir, shared));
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
  const kept = await w.inOrg(org, () => conversationsLeftBehind(org, leaving));
  expect(kept).to.deep.equal([ownerless.id]);
  await w.inOrg(org, () => chats.softDeleteByOwner(org, leaving, Date.now(), kept));
  expect((await w.inOrg(org, () => chats.findLive({ kind: 'chat' }, ownerless.id, org)))?.userId).to.equal(leaving);
  expect(await opens(ownerless, member)).to.deep.equal(both(ownerless));
  for (const reader of [heir, oldest, owner, stranger]) expect(await opens(ownerless, reader), 'not in the project').to.deep.equal([]);
  expect(await opens(ownerless, member, w.otherOrg), 'another org').to.deep.equal([]);
  for (const chat of [alone, closed]) {
    for (const reader of [member, heir, owner, oldest]) expect(await opens(chat, reader), 'nobody else could open it').to.deep.equal([]);
  }
}
