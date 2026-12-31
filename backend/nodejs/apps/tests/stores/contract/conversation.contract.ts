/**
 * Contract every ConversationRepository must meet. Store-neutral: the store
 * under test supplies the repository and a unit of work. Pins today's
 * behaviour: ordering and ties, soft deletes, write-member checks, populate,
 * the run lease, seq allocation, and the inputs the archive/redaction views use.
 */
import { EventEmitter } from 'node:events';
import { readFileSync } from 'fs';
import { join } from 'path';
import { expect } from 'chai';
import { shownTitle } from '../../../src/libs/utils/quoted-selection';
import { THREAD_LINES_OPEN, TYPED_AFTER_LINES, typedQuestion } from '../../../src/libs/utils/thread-text';
import { ConflictError } from '../../../src/libs/repositories/errors';
import { MAX_ANSWER_LOOKUP, MAX_CONVERSATION_ERRORS, setConversationRepository } from '../../../src/libs/repositories/conversation';
import { earlierFileOwnersOf, earlierOwnersOf } from '../../../src/libs/repositories/conversation/chat-files';
import { outsideUnit } from '../../../src/libs/db/uow';
import { onPlatformEvent } from '../../../src/libs/platform-events';
import { CURRENT_REDACTION_VERSION } from '../../../src/libs/repositories/conversation/record-redaction';
import type { ConversationListPart, ConversationRepository, ListAccess, MessageDto, NewMessage, NewSession, RunReservation, SessionListQuery, SessionScope } from '../../../src/libs/repositories/conversation';
import { SessionExistsError } from '../../../src/libs/repositories/conversation';
import { makeOrgContext, runWithOrgContext, system } from '../../../src/libs/context/orgContext';
import { AgentChatsOutOfProjectsMigration } from '../../../src/modules/configuration_manager/services/migrations/agent_chats_out_of_projects.migration';
import type { ScopedUnitOfWork } from './unit-of-work-scope';
import { ANSWER_CHOICE_FIELD, answerChoiceTurn } from '../../../src/modules/enterprise_search/utils/answer-choice-turn';
import { unverified, type CitationVerificationResult, type CitationVerificationWriter } from '../../../src/libs/repositories/citation-verification';
import { withMemories } from '../../../src/modules/agent-harness/domain/sources-read';
import { labelStateOf } from '../../../src/modules/enterprise_search/services/conversation/privacy/label';
import { rowAuthorOf } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { ownersRunFailures } from '../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import { buildUserQueryMessage, failInterruptedRun, historyTurns } from '../../../src/modules/enterprise_search/utils/utils';
import { NO_RECORD_OPTIONS } from '../../../src/libs/utils/card-options-access';
import { newReadable, redactMessagesFor, sourcesGivenBy, viewerOf, type ViewerMessage } from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import type { IMessage } from '../../../src/modules/enterprise_search/types/conversation.interfaces';

export interface ConversationFixture {
  repo: ConversationRepository;
  /** The same store with no org bound around its calls (the harness binds one around `repo`'s). */
  unbound: ConversationRepository;
  uow: ScopedUnitOfWork;
  /** True when a failed unit of work rolls back (replica set, PostgreSQL). */
  transactional: boolean;
  /** True when the store removes U+0000 from text before storing it (PostgreSQL cannot hold it). */
  stripsNul?: boolean;
  /** True on a store that applies an access policy's own conditions and changes (`EditionSessionFilter`); else refused. */
  editionPolicies?: boolean;
  /** False on a store that refuses access-version bumps (PostgreSQL keeps none). */
  aclVersions: boolean;
  newId(): string;
  /** Overwrites the stored appliedFilters of a session's messages past the store's write path, as an older release left them. */
  storeRawAppliedFilters(sessionId: string, appliedFilters: Record<string, unknown>): Promise<void>;
  /** Sets a requested record's finished redaction version, with no request id, past the store's write path, as an older release left it. */
  storeRawRedactionVersion(orgId: string, recordId: string, version: number): Promise<void>;
  /** The chat's rev and the row's change stamp, read outside the repository: a quiet close must move neither. */
  stampsOf?(ref: { orgId: string; sessionId: string; messageId: string }): Promise<{ rev?: number; changeRev?: number; updatedAt?: number }>;
  /** Resolves once a redaction waits for a row another unit holds. Absent where the store can't tell: the test waits a moment. */
  redactionWaits?(): Promise<void>;
  /** The same store's citation verification rows (CIT-3b: they go with their citations). */
  verifications: CitationVerificationWriter;
}

const CHAT: SessionScope = { kind: 'chat' };
const agent = (agentKey: string): SessionScope => ({ kind: 'agent', agentKey });
const HEX = /^[0-9a-f]{24}$/;

export function describeConversationContract(fx: ConversationFixture): void {
  const { repo, uow } = fx;
  const q = (org: string, user: string, over: Partial<SessionListQuery> = {}): SessionListQuery => ({
    orgId: org,
    userId: user,
    scope: CHAT,
    owned: true,
    shared: false,
    archived: 'no',
    sort: { lastActivityAt: -1, _id: -1 },
    skip: 0,
    limit: 50,
    ...over,
  });
  const userMsg = (content = 'hi'): NewMessage => ({ messageType: 'user_query', content, createdAt: new Date(), updatedAt: new Date() });
  const botMsg = (content = 'ok', over: Partial<NewMessage> = {}): NewMessage => ({
    messageType: 'bot_response',
    content,
    createdAt: new Date(),
    updatedAt: new Date(),
    ...over,
  });
  const open = async (org: string, user: string, over: Partial<NewSession> = {}, first = userMsg()) =>
    repo.openSession(
      {
        orgId: org,
        userId: user,
        initiator: user,
        title: 'chat',
        lastActivityAt: Date.now(),
        status: 'Inprogress',
        sessionType: 'chat',
        ...over,
      },
      first,
    );
  const actor = (org: string, user: string) => ({ orgId: org, userId: user });
  /** Runs `fn` as a request of `org` does: methods that take no org argument act for the bound one. */
  const asOrg = <T>(org: string, user: string, fn: () => Promise<T>): Promise<T> =>
    runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt' }), fn);

  describe('create and read', () => {
    it('openSession returns string ids and stores the first message at seq 1', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { modelInfo: { modelKey: 'k', modelName: 'n', modelProvider: 'p', chatMode: 'quick' } });
      expect(s._id).to.match(HEX);
      expect(s.orgId).to.equal(org);
      expect(s.userId).to.equal(user);
      expect(s.initiator).to.equal(user);
      const rows = await repo.listMessages(s._id, { orgId: org });
      expect(rows).to.have.length(1);
      expect(rows[0]!.dto.seq).to.equal(1);
      expect(rows[0]!.dto.sessionId).to.equal(s._id);
      expect(rows[0]!.dto.content).to.equal('hi');
    });

    it('appliedFilters keep people with their labels, and read back identically', async () => {
      const org = fx.newId(), user = fx.newId();
      const applied = {
        people: [
          { roles: ['author', 'editor'], ids: ['u1', 'u2'], labels: ['Priya Shah', 'Lee'] },
          { roles: ['assignee'], ids: ['u3'], labels: ['Sam'] },
        ],
      };
      const s = await open(org, user, {}, { ...userMsg('with filters'), appliedFilters: applied });
      const rows = await repo.listMessages(s._id, { orgId: org });
      expect(rows[0]!.dto.appliedFilters).to.deep.include(applied);
      const bare = await open(org, user, {}, userMsg('no filters'));
      const bareRows = await repo.listMessages(bare._id, { orgId: org });
      const stored = (bareRows[0]!.dto.appliedFilters ?? {}) as Record<string, unknown>;
      expect(stored).to.not.have.property('people');
    });

    it('appliedFilters keep whether a project chat was narrowed, either way, and say nothing when the question did not', async () => {
      const org = fx.newId(), user = fx.newId();
      for (const narrowed of [true, false]) {
        const s = await open(org, user, {}, { ...userMsg('asked'), appliedFilters: { apps: [], kb: [], narrowed } });
        const [row] = await repo.listMessages(s._id, { orgId: org });
        expect(row!.dto.appliedFilters).to.deep.equal({ apps: [], kb: [], narrowed });
      }
      const s = await open(org, user, {}, { ...userMsg('asked'), appliedFilters: { apps: [], kb: [] } });
      const [row] = await repo.listMessages(s._id, { orgId: org });
      expect(row!.dto.appliedFilters).to.deep.equal({ apps: [], kb: [] });
    });

    it('appliedFilters keep that the question was limited by something not stored', async () => {
      const org = fx.newId(), user = fx.newId();
      for (const applied of [{ limitedFurther: true }, { kb: [{ id: 'k' }], limitedFurther: true }]) {
        const s = await open(org, user, {}, { ...userMsg('asked'), appliedFilters: applied });
        const [row] = await repo.listMessages(s._id, { orgId: org });
        expect(row!.dto.appliedFilters).to.deep.equal(applied);
      }
    });

    it('appliedFilters keep which sources named with @ were picked for the chat too', async () => {
      const org = fx.newId(), user = fx.newId();
      const node = { name: 'Plans', nodeType: 'app', connector: 'KB', mentioned: true };
      const applied = { apps: [{ id: 'both', ...node, picked: true }, { id: 'named', ...node }], kb: [] };
      const s = await open(org, user, {}, { ...userMsg('asked'), appliedFilters: applied });
      const [row] = await repo.listMessages(s._id, { orgId: org });
      expect(row!.dto.appliedFilters).to.deep.equal(applied);
    });

    it('appliedFilters stored before people existed read back with exactly the stored keys', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, userMsg('old'));
      const old = {
        apps: [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }],
        kb: [],
        recordGroups: [],
        records: [],
        recordsExact: [],
      };
      await fx.storeRawAppliedFilters(s._id, old);
      const rows = await repo.listMessages(s._id, { orgId: org });
      expect(rows[0]!.dto.appliedFilters).to.deep.equal(old);
    });

    it('a caller-allocated id opens one session: a second open under it is refused SessionExistsError and writes nothing', async () => {
      const org = fx.newId(), user = fx.newId(), id = fx.newId();
      const first = await open(org, user, { id }, userMsg('first'));
      expect(first._id).to.equal(id);
      const again = await Promise.allSettled([open(org, user, { id }, userMsg('second')), open(org, user, { id }, userMsg('third'))]);
      for (const outcome of again) {
        expect(outcome.status).to.equal('rejected');
        expect((outcome as PromiseRejectedResult).reason).to.be.instanceOf(SessionExistsError);
      }
      const rows = await repo.listMessages(id, { orgId: org });
      expect(rows.map((r) => r.dto.content)).to.deep.equal(['first']);
      expect((await repo.findById(id))?.title).to.equal('chat');
    });

    it('two first opens racing under one unused id: exactly one session, with only the winner\'s first message', async () => {
      // What a firing retried at once relies on: the store decides, never a read before the insert.
      const org = fx.newId(), user = fx.newId(), id = fx.newId();
      const outcomes = await Promise.allSettled([open(org, user, { id }, userMsg('one')), open(org, user, { id }, userMsg('two'))]);
      const won = outcomes.filter((o) => o.status === 'fulfilled');
      const lost = outcomes.filter((o) => o.status === 'rejected');
      expect([won.length, lost.length]).to.deep.equal([1, 1]);
      expect((lost[0] as PromiseRejectedResult).reason).to.be.instanceOf(SessionExistsError);
      const winner = outcomes[0]!.status === 'fulfilled' ? 'one' : 'two';
      const rows = await repo.listMessages(id, { orgId: org });
      expect(rows.map((r) => r.dto.content)).to.deep.equal([winner]);
    });

    it('rolls the session back with its first message on a replica set, and not on a standalone server', async () => {
      const org = fx.newId(), user = fx.newId();
      let sessionId = '';
      try {
        await uow.run(async (tx) => {
          const s = await repo.openSession(
            { orgId: org, userId: user, initiator: user, lastActivityAt: 1, status: 'Inprogress', sessionType: 'chat' },
            userMsg(),
            tx,
          );
          sessionId = s._id;
          throw new Error('boom');
        }, { org });
      } catch {
        /* expected */
      }
      const page = await repo.listSessions(q(org, user));
      expect(page.total).to.equal(fx.transactional ? 0 : 1);
      expect(sessionId).to.match(HEX);
    });
  });

  describe('lists', () => {
    it('orders by the requested key with _id as the tie-break, newest first', async () => {
      const org = fx.newId(), user = fx.newId();
      const t = Date.now();
      const a = await open(org, user, { lastActivityAt: t, title: 'a' });
      const b = await open(org, user, { lastActivityAt: t, title: 'b' });
      const c = await open(org, user, { lastActivityAt: t + 10, title: 'c' });
      const page = await repo.listSessions(q(org, user));
      expect(page.rows.map((r) => r._id)).to.deep.equal([c._id, b._id, a._id]);
      expect(page.total).to.equal(3);
      const asc = await repo.listSessions(q(org, user, { sort: { title: 1, _id: -1 } }));
      expect(asc.rows.map((r) => r.title)).to.deep.equal(['a', 'b', 'c']);
    });

    it('a sort key that is no field of a session answers with every row in the order of creation, in the direction asked for', async () => {
      const org = fx.newId(), user = fx.newId();
      const a = await open(org, user, { title: 'a' });
      const b = await open(org, user, { title: 'b' });
      for (const key of ['constructor', 'toString', 'no_such_field']) {
        const desc = await repo.listSessions(q(org, user, { sort: { [key]: -1 } }));
        expect(desc.rows.map((r) => r._id), key).to.deep.equal([b._id, a._id]);
        const asc = await repo.listSessions(q(org, user, { sort: { [key]: 1 } }));
        expect(asc.rows.map((r) => r._id), key).to.deep.equal([a._id, b._id]);
      }
    });

    // The four a list can hold: two titled by their Slack thread's words (one a copy), shown as "Untitled", and two not.
    const block = 'The block between [BEGIN UNTRUSTED SLACK THREAD CONTEXT] and [END UNTRUSTED SLACK THREAD CONTEXT] below is 40';
    const threadChats = async (org: string, owner: string, member: string, over: Partial<NewSession> = {}) => {
      const made: Record<string, string> = {};
      const titles = { lines: 'Slack thread context:\nBob: The price is 40.', copy: `Fork of Fork of ${block}`, price: 'The price is 41', zebra: 'Zebra' };
      for (const [name, title] of Object.entries(titles)) {
        const s = await open(org, owner, { title, lastActivityAt: 100, ...over });
        await repo.setSharing(over.agentKey ? agent(over.agentKey) : CHAT, s._id, { isShared: true, sharedWith: [{ userId: member, accessLevel: 'read' }] });
        made[s._id] = name;
      }
      return (rows: Array<{ _id: string }>) => rows.map((r) => made[r._id]);
    };

    it('searches and orders by the titles as they are shown: the words of a Slack thread are none of them', async () => {
      const org = fx.newId(), owner = fx.newId(), member = fx.newId();
      for (const scope of [CHAT, agent('k1')]) {
        const kind: Partial<NewSession> = scope === CHAT ? {} : { sessionType: 'agent', agentKey: 'k1', conversationSource: 'agent_chat' };
        const names = await threadChats(org, owner, member, kind);
        const seen = (over: Partial<SessionListQuery>) => repo.listSessions(q(org, member, { scope, owned: false, shared: true, sharedAccess: 'read', ...over }));
        for (const [search, found] of [['price is 4', ['price']], ['price is 40', []], ['slack', []], ['Fork', []], ['below is 40', []], ['zeb', ['zebra']]] as const) {
          const page = await seen({ search, limit: 1 });
          expect([names(page.rows), page.total], search).to.deep.equal([found, found.length]);
          expect((await seen({ search, skip: 1, limit: 1 })).rows, search).to.deep.equal([]);
        }
        const untitled = await seen({ search: 'UNTITL', sort: { title: 1, _id: 1 } });
        expect([names(untitled.rows), untitled.total]).to.deep.equal([['lines', 'copy'], 2]);
        const ordered = names((await seen({ sort: { title: 1, _id: 1 } })).rows);
        expect(ordered).to.deep.equal(['price', 'lines', 'copy', 'zebra']);
        expect(names((await seen({ sort: { title: -1, _id: -1 } })).rows)).to.deep.equal([...ordered].reverse());
        expect(names((await seen({ sort: { title: 1, _id: 1 }, skip: 1, limit: 2 })).rows)).to.deep.equal(['lines', 'copy']);
        if (scope !== CHAT) {
          const mine = await repo.listAgentSharedWithMe({ orgId: org, userId: member, agentKey: 'k1', sort: { title: 1 }, skip: 0, limit: 3 });
          expect(names(mine)).to.deep.equal(['price', 'lines', 'copy']);
        }
      }
    });

    it('a search finds a question by the words it is read with, and a chat by the title it is shown with, and by no others', async () => {
      const org = fx.newId(), user = fx.newId();
      const { cases } = JSON.parse(readFileSync(join(__dirname, '../../../../../../contracts/harness/vectors/thread-text.json'), 'utf-8')) as { cases: Array<{ text: string }> };
      const marks = '\n\nCurrent slack message/query: '.repeat(3000);
      const texts = [...cases.map(({ text }) => text), `Slack thread context:\nBob: far${marks}near`, `Slack thread context:\nBob: ${'x'.repeat(200_000)}`,
        // Not as the bot writes it: read whole, so found by all its words.
        'Slack thread context: Bob: needle', '\nSlack  thread context:\nBob: near', 'The block between [BEGIN UNTRUSTED SLACK THREAD CONTEXT] and a tail'];
      const made: Array<{ id: string; text: string; title: string }> = [];
      for (const text of texts) {
        const title = text.slice(0, 100);
        const s = await open(org, user, { title }, userMsg(text));
        made.push({ id: s._id, text, title });
      }
      for (const word of ['And now?', 'and NOW', '40', 'Bob', 'needle', 'tail', 'First.', 'then?', 'why?', 'message', 'untrusted', 'see:', 'far', 'near', 'Untitled', 'title', 'context']) {
        const has = (shown: string | null | undefined): boolean => (shown ?? '').toLowerCase().includes(word.toLowerCase());
        const escaped = word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const { ids } = await repo.findIdsByContent(org, user, escaped);
        expect([...ids].sort(), `words: ${word}`).to.deep.equal(made.filter(({ text }) => has(typedQuestion(text))).map(({ id }) => id).sort());
        const { rows, total } = await repo.listSessions(q(org, user, { search: escaped, limit: 100 }));
        const titled = made.filter(({ title }) => has(shownTitle(title))).map(({ id }) => id).sort();
        expect([rows.map((r) => r._id).sort(), total], `titles: ${word}`).to.deep.equal([titled, titled.length]);
      }
    });

    it("a reader's own chat beside them is placed by what they show, whatever it is named", async () => {
      const org = fx.newId(), owner = fx.newId(), member = fx.newId();
      const names = await threadChats(org, owner, member);
      const own = await open(org, member, { title: 'mine', lastActivityAt: 100 });
      const order = async (title: string, direction: 1 | -1) => {
        await repo.replaceTitle(own._id, org, (await repo.findById(own._id))!.title ?? '', title);
        const { rows } = await repo.listSessions(q(org, member, { shared: true, sort: { title: direction, _id: direction } }));
        return names(rows).map((name) => name ?? 'own');
      };
      for (const direction of [1, -1] as const) {
        const [low, high] = [await order('Slack thread context: Bob: The price is 3', direction), await order('Slack thread context: Bob: The price is 5', direction)];
        expect(low).to.deep.equal(high);
        expect(await order('Slack', direction)).to.deep.equal(await order('Sxxxx', direction));
        expect(await order('The', direction)).to.deep.equal(await order('The block between [C', direction));
      }
    });

    it('a list with its pins first, and the archive, search and order by those titles too', async () => {
      const org = fx.newId(), owner = fx.newId(), member = fx.newId();
      const names = await threadChats(org, owner, member);
      const list = (over: object) =>
        repo.listConversations({
          scope: { access: { kind: 'chat', owned: true, shareRows: true, projectIds: [] } },
          archived: 'no', orgId: org, userId: member, sort: { title: 1, _id: 1 }, skip: 0, limit: 50, countCap: 0, ...over,
        } as Parameters<ConversationRepository['listConversations']>[0]);
      const all = await list({});
      expect([names(all.rows), all.total]).to.deep.equal([['price', 'lines', 'copy', 'zebra'], 4]);
      const lines = all.rows[1]!._id;
      // PostgreSQL refuses pins of shared chats, as it does an access policy's own conditions.
      if (fx.editionPolicies) {
        const pinned = await list({ ownPinIds: [lines], skip: 0, limit: 3 });
        expect(names(pinned.rows)).to.deep.equal(['lines', 'price', 'copy']);
      }
      const none = await list({ search: { escaped: 'price is 40', contentMatchIds: [] } });
      expect([none.rows, none.total]).to.deep.equal([[], 0]);
      // Found by what its own person wrote in it, whatever its title.
      expect(names((await list({ search: { escaped: 'price is 40', contentMatchIds: [lines] } })).rows)).to.deep.equal(['lines']);

      const project = fx.newId();
      const inProject = await threadChats(org, owner, fx.newId(), { projectId: project, projectVisibility: 'project' });
      const ofProject = (over: object) =>
        list({
          scope: { access: { kind: 'chat', owned: true, shareRows: true, projectIds: [project] } },
          projectFilter: { kind: 'project', id: project }, ...over,
        });
      expect(inProject((await ofProject({})).rows)).to.deep.equal(['price', 'lines', 'copy', 'zebra']);
      expect(inProject((await ofProject({ sort: { title: -1, _id: -1 }, skip: 1, limit: 2 })).rows)).to.deep.equal(['copy', 'lines']);
      const inIt = await ofProject({ search: { escaped: 'price is 4', contentMatchIds: [] }, limit: 1 });
      expect([inProject(inIt.rows), inIt.total]).to.deep.equal([['price'], 1]);

      for (const row of all.rows) await repo.setArchived(CHAT, row._id, org, { by: owner });
      const put = await repo.listSessions(q(org, member, { owned: false, shared: true, archived: 'only', sort: { title: 1, _id: 1 } }));
      expect(names(put.rows)).to.deep.equal(['price', 'lines', 'copy', 'zebra']);
      const archived = (escapedSearch: string) =>
        repo.searchArchived({ orgId: org, userId: member, escapedSearch, contentMatchIds: [], deletedAgentKeys: null, skip: 0, limit: 10 });
      const hit = await archived('price is 4');
      expect([names(hit.rows), hit.assistantCount]).to.deep.equal([['price'], 1]);
      const miss = await archived('price is 40');
      expect([miss.rows, miss.assistantCount, miss.agentCount]).to.deep.equal([[], 0, 0]);
    });

    it('paginates with skip and limit, and the total ignores them', async () => {
      const org = fx.newId(), user = fx.newId();
      for (let i = 0; i < 5; i++) await open(org, user, { lastActivityAt: 100 + i, title: `t${i}` });
      const page = await repo.listSessions(q(org, user, { skip: 1, limit: 2 }));
      expect(page.rows.map((r) => r.title)).to.deep.equal(['t3', 't2']);
      expect(page.total).to.equal(5);
    });

    it('omits __v and keeps the lean key set; internal fields stay out of list rows', async () => {
      const org = fx.newId(), user = fx.newId();
      await open(org, user);
      const [row] = (await repo.listSessions(q(org, user))).rows;
      expect(row).to.not.have.property('__v');
      expect(row).to.not.have.property('nextSeq');
      expect(row).to.not.have.property('sessionType');
      expect(row).to.not.have.property('activeRunId');
      expect(row!._id).to.match(HEX);
    });

    it('hides temporary chats from lists', async () => {
      const org = fx.newId(), user = fx.newId();
      await open(org, user, { title: 'kept' });
      await open(org, user, {
        title: 'hidden',
        isTemporary: true,
        expiresAt: new Date(Date.now() + 60_000),
      });
      const page = await repo.listSessions(q(org, user));
      expect(page.rows.map((r) => r.title)).to.deep.equal(['kept']);
      expect(page.total).to.equal(1);
    });

    it('hides other orgs and soft-deleted rows', async () => {
      const org = fx.newId(), other = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await open(other, user);
      expect((await repo.listSessions(q(org, user))).total).to.equal(2 - 1);
      await repo.softDelete(s._id, actor(org, user));
      expect((await repo.listSessions(q(org, user))).total).to.equal(0);
    });

    it('lists rows shared with the user only when isShared and the user is a member', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), stranger = fx.newId();
      const s = await open(org, owner);
      await repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      const shared = (u: string) => repo.listSessions(q(org, u, { owned: false, shared: true, omitSharedWith: true }));
      const mine = await shared(reader);
      expect(mine.total).to.equal(1);
      expect(mine.rows[0]).to.not.have.property('sharedWith');
      expect((await shared(stranger)).total).to.equal(0);
      // Listed as owner it still has the member list.
      expect((await repo.listSessions(q(org, owner))).rows[0]!.sharedWith).to.have.length(1);
      // isShared false hides the member entry.
      await repo.setSharing(CHAT, s._id, { isShared: false, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      expect((await shared(reader)).total).to.equal(0);
    });

    it('lists agent chats shared with the user only when the shared list asks for them; owned lists stay plain chats', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId();
      const plain = await open(org, owner);
      const agentChat = await open(org, owner, { sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      await repo.setSharing(CHAT, plain._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      await repo.setSharing(agent('ag'), agentChat._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      const shared = (over: Partial<SessionListQuery> = {}) => repo.listSessions(q(org, reader, { owned: false, shared: true, ...over }));
      expect((await shared()).rows.map((r) => r._id)).to.deep.equal([plain._id]);
      const withAgents = await shared({ sharedIncludesAgentChats: true });
      expect(withAgents.rows.map((r) => r._id).sort()).to.deep.equal([plain._id, agentChat._id].sort());
      expect(withAgents.total).to.equal(2);
      // The owner's own list keeps to plain chats whatever the flag says.
      expect((await repo.listSessions(q(org, owner, { sharedIncludesAgentChats: true }))).rows.map((r) => r._id)).to.deep.equal([plain._id]);
    });

    it('shows project-visible chats to members of the project', async () => {
      const org = fx.newId(), owner = fx.newId(), member = fx.newId(), project = fx.newId();
      const a = await open(org, owner, { projectId: project, projectVisibility: 'project' });
      await open(org, owner, { projectId: project, projectVisibility: 'private' });
      const page = await repo.listSessions(q(org, member, { owned: false, shared: true, accessibleProjectIds: [project] }));
      expect(page.rows.map((r) => r._id)).to.deep.equal([a._id]);
      expect((await repo.listSessions(q(org, member, { owned: false, shared: true }))).total).to.equal(0);
    });

    it('filters by search over titles and content-matched ids, date range, shared flag and project', async () => {
      const org = fx.newId(), user = fx.newId(), project = fx.newId();
      const a = await open(org, user, { title: 'Quarterly plan', projectId: project });
      const b = await open(org, user, { title: 'Other' });
      expect((await repo.listSessions(q(org, user, { search: 'quarter' }))).rows.map((r) => r._id)).to.deep.equal([a._id]);
      const viaContent = await repo.listSessions(q(org, user, { search: 'zzz', contentMatchIds: [b._id] }));
      expect(viaContent.rows.map((r) => r._id)).to.deep.equal([b._id]);
      const future = new Date(Date.now() + 3600_000);
      expect((await repo.listSessions(q(org, user, { startDate: future }))).total).to.equal(0);
      expect((await repo.listSessions(q(org, user, { endDate: future }))).total).to.equal(2);
      expect((await repo.listSessions(q(org, user, { isSharedFilter: true }))).total).to.equal(0);
      expect((await repo.listSessions(q(org, user, { projectFilter: { kind: 'project', id: project } }))).rows[0]!._id).to.equal(a._id);
      expect((await repo.listSessions(q(org, user, { projectFilter: { kind: 'unassigned' } }))).rows[0]!._id).to.equal(b._id);
    });

    it('splits chats from agent chats and filters archives', async () => {
      const org = fx.newId(), user = fx.newId();
      const chat = await open(org, user);
      const ag = await open(org, user, { sessionType: 'agent', agentKey: 'a1', conversationSource: 'agent_chat' });
      expect((await repo.listSessions(q(org, user))).rows.map((r) => r._id)).to.deep.equal([chat._id]);
      const agentList = await repo.listSessions(q(org, user, { scope: agent('a1'), archived: 'notTrue' }));
      expect(agentList.rows.map((r) => r._id)).to.deep.equal([ag._id]);
      expect((await repo.listSessions(q(org, user, { scope: agent('other'), archived: 'notTrue' }))).total).to.equal(0);
      await repo.setArchived(CHAT, chat._id, org, { by: user });
      expect((await repo.listSessions(q(org, user))).total).to.equal(0);
      const archived = await repo.listSessions(q(org, user, { archived: 'only' }));
      expect(archived.rows.map((r) => r._id)).to.deep.equal([chat._id]);
      expect(archived.rows[0]!.archivedBy).to.equal(user);
    });

    it('findVisibleSummary returns the projection the page needs, only for visible rows', async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const s = await open(org, user);
      const sum = await repo.findVisibleSummary(q(org, user, { id: s._id }));
      expect(sum).to.include({ _id: s._id, orgId: org, initiator: user });
      expect(sum).to.not.have.property('userId');
      expect(await repo.findVisibleSummary(q(org, other, { id: s._id }))).to.equal(null);
    });
  });

  describe('write-member checks', () => {
    it('admits the owner only on a plain chat: a member with an old write entry is read-only, and a stranger has no access', async () => {
      const org = fx.newId(), owner = fx.newId(), writer = fx.newId(), reader = fx.newId(), stranger = fx.newId();
      const s = await open(org, owner);
      await repo.setSharing(CHAT, s._id, {
        isShared: true,
        sharedWith: [{ userId: writer, accessLevel: 'write' }, { userId: reader, accessLevel: 'read' }],
      });
      const can = async (u: string) => !!(await repo.findForTurn(CHAT, s._id, actor(org, u)));
      expect(await can(owner)).to.equal(true);
      expect(await can(writer)).to.equal(false);
      expect(await can(reader)).to.equal(false);
      expect(await can(stranger)).to.equal(false);
    });

    it('requires isShared for write membership and honours the scope', async () => {
      const org = fx.newId(), owner = fx.newId(), writer = fx.newId();
      const s = await open(org, owner);
      await repo.setSharing(CHAT, s._id, { isShared: false, sharedWith: [{ userId: writer, accessLevel: 'write' }] });
      expect(await repo.findForTurn(CHAT, s._id, actor(org, writer))).to.equal(null);
      expect(await repo.findForTurn(agent('x'), s._id, actor(org, owner))).to.equal(null);
      expect(await repo.findForTurn(CHAT, s._id, actor(fx.newId(), owner))).to.equal(null);
    });

    it('agent access: member level and malformed ids', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId();
      const s = await open(org, owner, { sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      await repo.setSharing(agent('ag'), s._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      expect(await repo.findAgentWithAccess(s._id, 'ag', actor(org, reader), 'read')).to.not.equal(null);
      expect(await repo.findAgentWithAccess(s._id, 'ag', actor(org, reader), 'write')).to.equal(null);
      expect(await repo.findAgentWithAccess(s._id, 'ag', actor(org, owner), 'write')).to.not.equal(null);
      expect(await repo.findAgentWithAccess(s._id, 'zz', actor(org, owner), 'read')).to.equal(null);
      expect(await repo.findAgentWithAccess('not-an-id', 'ag', actor(org, owner), 'read')).to.equal(null);
    });

    it('find* owner lookups', async () => {
      const org = fx.newId(), owner = fx.newId(), writer = fx.newId();
      const s = await open(org, owner, { title: 'mine' });
      await repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [{ userId: writer, accessLevel: 'write' }] });
      expect(await repo.findOwned(CHAT, s._id, actor(org, owner))).to.not.equal(null);
      expect(await repo.findOwned(CHAT, s._id, actor(org, writer))).to.equal(null);
      expect(await repo.findOwnedByInitiator(CHAT, s._id, actor(org, owner))).to.not.equal(null);
      expect(await repo.findForShare(s._id, actor(org, owner))).to.not.equal(null);
      expect(await repo.findForShare(s._id, actor(org, writer))).to.equal(null);
      expect(await repo.findForUnshare(s._id, actor(org, owner))).to.not.equal(null);
      // A plain-chat lookup never finds an agent chat, and the agent scope never finds a plain chat.
      const ag = await open(org, owner, { sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      expect(await repo.findForShare(ag._id, actor(org, owner))).to.equal(null);
      expect(await repo.findForShare(ag._id, actor(org, owner), agent('ag'))).to.not.equal(null);
      expect(await repo.findForShare(ag._id, actor(org, owner), agent('zz'))).to.equal(null);
      expect(await repo.findForUnshare(ag._id, actor(org, owner), agent('ag'))).to.not.equal(null);
      expect(await repo.findForUnshare(s._id, actor(org, owner), agent('ag'))).to.equal(null);
      // The guard's grant: any caller, but only a live row of that org and that kind.
      expect((await repo.findGranted(CHAT, s._id, org))?._id).to.equal(s._id);
      expect(await repo.findGranted(agent('ag'), s._id, org)).to.equal(null);
      expect((await repo.findGranted(agent('ag'), ag._id, org))?._id).to.equal(ag._id);
      expect(await repo.findGranted(agent('zz'), ag._id, org)).to.equal(null);
      expect(await repo.findGranted(CHAT, s._id, fx.newId())).to.equal(null);
      expect(await repo.findArchivable(CHAT, s._id, actor(org, owner))).to.not.equal(null);
      // userId must be the owner even for a write member.
      expect(await repo.findArchivable(CHAT, s._id, actor(org, writer))).to.equal(null);
      expect(await repo.findDeletable(s._id, actor(org, owner))).to.not.equal(null);
      expect(await repo.findForFeedback(CHAT, s._id, actor(org, writer))).to.not.equal(null);
      expect(await repo.findForFeedback(CHAT, s._id, actor(org, fx.newId()))).to.equal(null);
    });

    // Two share changes made from the same read: the first writes and moves the counter, the second finds the chat
    // changed and writes nothing, so it cannot put back a person the first one removed (an over-share).
    it('setSharing with the counter it read writes only while the chat is still at it, in the org, and live', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId();
      const s = await open(org, owner);
      await repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      const read = (await repo.findGranted(CHAT, s._id, org))!;
      const unshare = await repo.setSharing(CHAT, s._id, { isShared: false, sharedWith: [], clearShareLink: true, orgId: org, expectedRev: read.rev });
      expect(unshare, 'the first change writes').to.not.equal(null);
      expect(unshare!.rev).to.equal((read.rev ?? 0) + 1);
      const stale = await repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }], orgId: org, expectedRev: read.rev });
      expect(stale, 'a change from the same read writes nothing').to.equal(null);
      expect((await repo.findGranted(CHAT, s._id, org))!.isShared).to.equal(false);
      const now = (await repo.findGranted(CHAT, s._id, org))!;
      // Another org's write is refused or writes nothing (PostgreSQL refuses a unit bound to another org).
      expect(await repo.setSharing(CHAT, s._id, { sharedWith: [], orgId: fx.newId(), expectedRev: now.rev }).catch(() => null), 'another org').to.equal(null);
      expect((await repo.findGranted(CHAT, s._id, org))!.rev).to.equal(now.rev);
      await repo.softDelete(s._id, actor(org, owner));
      expect(await repo.setSharing(CHAT, s._id, { sharedWith: [], orgId: org, expectedRev: now.rev }), 'a deleted chat').to.equal(null);
    });

    it('setSharing carries the access-version update in its write, or refuses it on a store that keeps none', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId();
      const s = await open(org, owner);
      const before = (await repo.findGranted(CHAT, s._id, org))!;
      const write = repo.setSharing(CHAT, s._id, {
        isShared: true,
        sharedWith: [{ userId: reader, accessLevel: 'read' }],
        aclBump: { $inc: { __v: 1 } },
      });
      const after = async () => (await repo.findGranted(CHAT, s._id, org))!;
      if (!fx.aclVersions) {
        const refused = await write.then(() => undefined, (e: unknown) => e);
        expect((refused as Error)?.message).to.equal('Access versions are not kept on this document store');
        expect((await after()).isShared).to.equal(false);
        return;
      }
      await write;
      expect((await after()).__v).to.equal((before.__v ?? 0) + 1);
      expect((await after()).isShared).to.equal(true);
      // With the revision check too, both counters move.
      const at = await after();
      await repo.setSharing(CHAT, s._id, { sharedWith: [], aclBump: { $inc: { __v: 1 } }, orgId: org, expectedRev: at.rev });
      expect((await after()).__v).to.equal((at.__v ?? 0) + 1);
      expect((await after()).rev).to.equal((at.rev ?? 0) + 1);
    });
  });

  describe('change', () => {
    it('recordRunState sets, clears and appends, and bumps __v with the error array like a document save', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const done = await repo.recordRunState(s._id, {
        status: 'Failed',
        failReason: 'bad',
        lastActivityAt: 5,
        modelInfo: { modelKey: 'k2', modelName: undefined },
        appendError: { message: 'bad', errorType: 'x', metadata: new Map([['code', 'x']]) },
      });
      expect(done).to.include({ status: 'Failed', failReason: 'bad', lastActivityAt: 5 });
      expect(done!.modelInfo!.modelKey).to.equal('k2');
      expect(done!.conversationErrors).to.have.length(1);
      expect(done!.conversationErrors![0]!.message).to.equal('bad');
      expect(done!.conversationErrors![0]!.timestamp).to.be.instanceOf(Date);
      expect(done!.__v).to.equal(1);
      const cleared = await repo.recordRunState(s._id, { status: 'Inprogress', failReason: null });
      expect(cleared).to.not.have.property('failReason');
      expect(cleared!.conversationErrors).to.have.length(1);
      expect(await repo.recordRunState(fx.newId(), { status: 'Complete' })).to.equal(null);
    });

    it('setTitle, setSharing (and clearing the link), setArchived round trip', async () => {
      const org = fx.newId(), user = fx.newId(), m = fx.newId();
      const s = await open(org, user);
      expect((await repo.setTitle(s._id, 'new'))!.title).to.equal('new');
      const shared = await repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [{ userId: m, accessLevel: 'read' }] });
      expect(shared).to.include({ isShared: true });
      expect(shared!.sharedWith![0]).to.include({ userId: m, accessLevel: 'read' });
      const unshared = await repo.setSharing(CHAT, s._id, { isShared: false, sharedWith: [], clearShareLink: true });
      expect(unshared).to.include({ isShared: false });
      expect(unshared!.sharedWith).to.deep.equal([]);
      const arch = await repo.setArchived(CHAT, s._id, org, { by: user });
      expect(arch).to.include({ isArchived: true, archivedBy: user });
      const back = await repo.setArchived(CHAT, s._id, org, null);
      expect(back).to.include({ isArchived: false });
      expect(back!.archivedBy).to.equal(null);
      expect(await repo.setArchived(agent('a'), s._id, org, { by: user })).to.equal(null);
    });

    it('setArchived writes only a live chat of the org it names', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      // Another org's write is refused or writes nothing (PostgreSQL refuses a unit bound to another org).
      expect(await repo.setArchived(CHAT, s._id, fx.newId(), { by: user }).catch(() => null), 'another org').to.equal(null);
      expect((await repo.findById(s._id))!.isArchived ?? false).to.equal(false);
      await repo.softDelete(s._id, actor(org, user));
      expect(await repo.setArchived(CHAT, s._id, org, { by: user }), 'a deleted chat').to.equal(null);
    });

    it('replaceTitle writes only over the title it expects, in the chat\'s own org, and in the unit of work it is given', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { title: 'old' });
      const titleOf = async () => (await repo.findById(s._id))!.title;
      expect(await repo.replaceTitle(s._id, fx.newId(), 'old', 'another org')).to.equal(false);
      expect(await repo.replaceTitle(s._id, org, 'renamed meanwhile', 'lost')).to.equal(false);
      expect(await repo.replaceTitle(fx.newId(), org, 'old', 'no such chat')).to.equal(false);
      expect(await titleOf()).to.equal('old');
      expect(await repo.replaceTitle(s._id, org, 'old', 'new')).to.equal(true);
      expect(await titleOf()).to.equal('new');
      expect(await repo.replaceTitle(s._id, org, 'old', 'newer')).to.equal(false);
      try {
        await uow.run(async (tx) => {
          expect(await repo.replaceTitle(s._id, org, 'new', 'rolled back', tx)).to.equal(true);
          throw new Error('boom');
        }, { org });
      } catch {
        /* expected */
      }
      expect(await titleOf()).to.equal(fx.transactional ? 'new' : 'rolled back');
    });

    it('replaceTitle leaves updatedAt as it was: a title rewritten for its readers is no edit of the chat', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { title: 'old' });
      const updatedAt = async () => (await repo.findById(s._id))!.updatedAt;
      const before = await updatedAt();
      expect(before).to.be.instanceOf(Date);
      // A write that dated the chat would date it at least this much later.
      await new Promise((resolve) => setTimeout(resolve, 5));
      expect(await repo.replaceTitle(s._id, org, 'old', 'new')).to.equal(true);
      expect(await updatedAt()).to.deep.equal(before);
    });

    it('softDelete marks the row, hides it, and reports the citations of its messages', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [cit] = await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId: 'r', recordName: 'n', origin: 'o' } }]);
      await repo.appendMessages(s._id, org, [botMsg('a', { citations: [{ citationId: cit!._id }] })]);
      const res = await repo.softDelete(s._id, actor(org, user));
      expect(res!.session).to.include({ isDeleted: true, deletedBy: user });
      expect(res!.citationIds).to.deep.equal([cit!._id]);
      expect(await repo.findOwned(CHAT, s._id, actor(org, user))).to.equal(null);
      let err: unknown;
      try {
        await repo.softDelete(s._id, actor(org, user));
      } catch (e) {
        err = e;
      }
      expect((err as Error).message).to.equal('Conversation not found');
    });

    it('softDeleteAgent, project link and visibility', async () => {
      const org = fx.newId(), user = fx.newId(), project = fx.newId();
      const s = await open(org, user, { sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      const linked = await asOrg(org, user, () => repo.setProjectLink(agent('ag'), s._id, { projectId: project, projectVisibility: 'private' }));
      expect(linked).to.include({ projectId: project, projectVisibility: 'private' });
      expect((await asOrg(org, user, () => repo.setProjectVisibility(agent('ag'), s._id, 'project')))!.projectVisibility).to.equal('project');
      const unlinked = await asOrg(org, user, () => repo.setProjectLink(agent('ag'), s._id, null));
      expect(unlinked).to.not.have.property('projectId');
      const del = await repo.softDeleteAgent(s._id, org, user, 'ag');
      expect(del).to.include({ isDeleted: true, deletedBy: user });
      expect(await asOrg(org, user, () => repo.setProjectLink(CHAT, s._id, null))).to.equal(null);
    });

    it('project link and visibility write only a session of the org the call runs as', async () => {
      const orgA = fx.newId(), orgB = fx.newId(), user = fx.newId(), project = fx.newId(), other = fx.newId();
      const b = await open(orgB, user);
      await asOrg(orgB, user, () => repo.setProjectLink(CHAT, b._id, { projectId: project, projectVisibility: 'private' }));
      await asOrg(orgA, user, async () => {
        expect(await repo.setProjectLink(CHAT, b._id, { projectId: other, projectVisibility: 'project' }), 'link').to.equal(null);
        expect(await repo.setProjectLink(CHAT, b._id, null), 'unlink').to.equal(null);
        expect(await repo.setProjectVisibility(CHAT, b._id, 'project'), 'visibility').to.equal(null);
      });
      expect(await repo.findById(b._id)).to.include({ projectId: project, projectVisibility: 'private' });
    });

    describe('agent chats out of projects', () => {
      const AG = 'ag-out';
      /** Every agent chat in a project the cross-org read lists, by id; other tests' chats are left out by org. */
      const listedIn = async (orgs: readonly string[]) => {
        const all = [];
        for (let after: string | null = null; ; ) {
          const page = await fx.unbound.listAgentSessionsInProjects(after, 2);
          all.push(...page);
          if (page.length < 2) break;
          after = page[page.length - 1]!.id;
        }
        const ids = all.map((r) => r.id);
        expect(ids, 'by id, each once').to.deep.equal([...ids].sort());
        return new Map(all.filter((r) => orgs.includes(r.orgId)).map((r) => [r.id, r] as const));
      };

      it('lists, across orgs, the live agent chats in a project, with their visibility and whether anyone is named', async () => {
        const orgA = fx.newId(), orgB = fx.newId(), user = fx.newId(), reader = fx.newId(), project = fx.newId();
        const agentChat = (org: string, over: Partial<NewSession> = {}) =>
          open(org, user, { sessionType: 'agent', agentKey: AG, conversationSource: 'agent_chat', ...over });
        const privateOne = await agentChat(orgA, { projectId: project, projectVisibility: 'private' });
        const readable = await agentChat(orgB, { projectId: project, projectVisibility: 'project' });
        const named = await agentChat(orgA, { projectId: project });
        await repo.setSharing(agent(AG), named._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }], orgId: orgA });
        const outside = await agentChat(orgA);
        const plain = await open(orgA, user, { projectId: project, projectVisibility: 'project' });
        const deleted = await agentChat(orgA, { projectId: project });
        await repo.softDeleteAgent(deleted._id, orgA, user, AG);

        const listed = await listedIn([orgA, orgB]);
        expect([...listed.keys()].sort()).to.deep.equal([privateOne._id, readable._id, named._id].sort());
        expect(listed.get(privateOne._id)).to.deep.include({ orgId: orgA, userId: user, agentKey: AG, projectId: project, projectVisibility: 'private', hasMembers: false });
        expect(listed.get(readable._id)).to.deep.include({ orgId: orgB, projectId: project, projectVisibility: 'project', hasMembers: false });
        expect(listed.get(named._id)).to.deep.include({ orgId: orgA, hasMembers: true });
        expect(listed.has(outside._id) || listed.has(plain._id) || listed.has(deleted._id)).to.equal(false);
      });

      it('moves an agent chat out once, as an unlink does, and leaves everything else as it was', async () => {
        const org = fx.newId(), user = fx.newId(), project = fx.newId(), other = fx.newId();
        const s = await open(org, user, { sessionType: 'agent', agentKey: AG, conversationSource: 'agent_chat', projectId: project, projectVisibility: 'project' });
        const plain = await open(org, user, { projectId: project, projectVisibility: 'project' });
        const before = (await repo.findById(s._id))!;
        // The chat is an agent chat in the project.
        expect(before).to.include({ projectId: project, projectVisibility: 'project' });

        expect(await fx.unbound.moveAgentSessionOutOfProject({ orgId: fx.newId(), id: s._id, projectId: project }, {}), 'another org').to.equal(false);
        expect(await fx.unbound.moveAgentSessionOutOfProject({ orgId: org, id: s._id, projectId: other }, {}), 'another project').to.equal(false);
        expect(await fx.unbound.moveAgentSessionOutOfProject({ orgId: org, id: plain._id, projectId: project }, {}), 'a plain chat').to.equal(false);
        expect(await repo.findById(s._id)).to.include({ projectId: project, projectVisibility: 'project', rev: before.rev });

        expect(await fx.unbound.moveAgentSessionOutOfProject({ orgId: org, id: s._id, projectId: project }, {})).to.equal(true);
        const after = (await repo.findById(s._id))!;
        expect(after.projectId ?? null).to.equal(null);
        expect(after.projectVisibility ?? null).to.equal(null);
        expect(after.rev).to.equal((before.rev ?? 0) + 1);
        expect(after).to.include({ agentKey: AG, userId: user, isDeleted: false });
        expect((await listedIn([org])).size).to.equal(0);

        // Again: nothing left to move, nothing written.
        expect(await fx.unbound.moveAgentSessionOutOfProject({ orgId: org, id: s._id, projectId: project }, {})).to.equal(false);
        expect((await repo.findById(s._id))!.rev).to.equal(after.rev);
        expect(await repo.findById(plain._id)).to.include({ projectId: project, projectVisibility: 'project' });
      });

      it('reads one again as the cross-org read lists it, only while it is still a live agent chat in a project', async () => {
        const org = fx.newId(), user = fx.newId(), reader = fx.newId(), project = fx.newId();
        const agentChat = (over: Partial<NewSession> = {}) =>
          open(org, user, { sessionType: 'agent', agentKey: AG, conversationSource: 'agent_chat', ...over });
        const named = await agentChat({ projectId: project, projectVisibility: 'project' });
        await repo.setSharing(agent(AG), named._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }], orgId: org });
        const outside = await agentChat();
        const plain = await open(org, user, { projectId: project, projectVisibility: 'project' });
        const deleted = await agentChat({ projectId: project });
        await repo.softDeleteAgent(deleted._id, org, user, AG);
        const listed = (await listedIn([org])).get(named._id);
        // The world: the cross-org read lists the named agent chat, and only it, in this org.
        expect(listed).to.deep.include({ orgId: org, projectId: project, projectVisibility: 'project', hasMembers: true });

        expect(await fx.unbound.findAgentSessionInProject(org, named._id)).to.deep.equal(listed);
        expect(await fx.unbound.findAgentSessionInProject(fx.newId(), named._id), 'another org').to.equal(null);
        for (const [id, why] of [[outside._id, 'in no project'], [plain._id, 'a plain chat'], [deleted._id, 'deleted'], ['nope', 'not an id']] as const)
          expect(await fx.unbound.findAgentSessionInProject(org, id), why).to.equal(null);
      });

      it('moves out a chat whose project changed after the page was read, by reading it again; one that changes again is counted as skipped', async () => {
        const org = fx.newId(), user = fx.newId(), project = fx.newId();
        const agentChat = () => open(org, user, { sessionType: 'agent', agentKey: AG, conversationSource: 'agent_chat', projectId: project, projectVisibility: 'private' });
        const [once, always, calm] = [await agentChat(), await agentChat(), await agentChat()];
        // Another server moves a chat to another project (a real write), as an older build can during a rolling start.
        const lastProject = new Map<string, string>();
        const relink = async (id: string) => {
          const to = fx.newId();
          await asOrg(org, user, () => repo.setProjectLink(agent(AG), id, { projectId: to, projectVisibility: 'private' }));
          lastProject.set(id, to);
        };
        const racing = (raceOnRead: boolean) =>
          new Proxy(fx.unbound, {
            get(t, p) {
              const v = Reflect.get(t, p) as unknown;
              if (p === 'listAgentSessionsInProjects')
                return async (after: string | null, limit: number) => {
                  // This org's chats only, in the store's own pages (other tests leave theirs in other orgs).
                  const page = [];
                  for (let cursor = after; ; ) {
                    const got = await t.listAgentSessionsInProjects(cursor, limit);
                    page.push(...got.filter((x) => x.orgId === org));
                    if (got.length < limit || page.length >= limit) break;
                    cursor = got[got.length - 1]!.id;
                  }
                  page.splice(limit);
                  // Lands after the page is read and before the first write.
                  if (raceOnRead) for (const x of page) if (x.id !== calm._id) await relink(x.id);
                  return page;
                };
              if (p === 'findAgentSessionInProject')
                return async (orgId: string, id: string) => {
                  const again = await t.findAgentSessionInProject(orgId, id);
                  // Lands again between the second read and the second write, for one chat only.
                  if (raceOnRead && id === always._id) await relink(id);
                  return again;
                };
              return typeof v === 'function' ? (v as (...a: unknown[]) => unknown).bind(t) : v;
            },
          });
        const log = { info: () => undefined, warn: () => undefined, error: () => undefined, debug: () => undefined };

        const first = await new AgentChatsOutOfProjectsMigration(log as never, racing(true), 10).run();

        // The race happened: both chats were moved to another project after the page was read.
        expect([lastProject.has(once._id), lastProject.has(always._id)]).to.deep.equal([true, true]);
        expect(first).to.deep.equal({ found: 3, projectReadable: 0, withMembers: 0, moved: 2, skipped: 1, errored: 0 });
        expect((await repo.findById(once._id))!.projectId ?? null, 'read again and moved').to.equal(null);
        expect((await repo.findById(calm._id))!.projectId ?? null).to.equal(null);
        expect((await repo.findById(always._id))!.projectId, 'left where the last move put it').to.equal(lastProject.get(always._id));

        // The next start moves it.
        const second = await new AgentChatsOutOfProjectsMigration(log as never, racing(false), 10).run();
        expect(second).to.deep.equal({ found: 1, projectReadable: 0, withMembers: 0, moved: 1, skipped: 0, errored: 0 });
        expect((await repo.findById(always._id))!.projectId ?? null).to.equal(null);
      });

      it("carries the access policy's change in the same write, or refuses it on a store that keeps none", async () => {
        const org = fx.newId(), user = fx.newId(), project = fx.newId();
        const s = await open(org, user, { sessionType: 'agent', agentKey: AG, conversationSource: 'agent_chat', projectId: project });
        const before = (await repo.findById(s._id))!;
        const move = fx.unbound.moveAgentSessionOutOfProject({ orgId: org, id: s._id, projectId: project }, { $inc: { __v: 1 } });
        if (!fx.aclVersions) {
          const refused = await move.then(() => undefined, (e: unknown) => e);
          expect((refused as Error)?.message).to.equal('Access versions are not kept on this document store');
          expect((await repo.findById(s._id))!.projectId).to.equal(project);
          return;
        }
        expect(await move).to.equal(true);
        const after = (await repo.findById(s._id))!;
        expect(after.projectId ?? null).to.equal(null);
        // Both counters move.
        expect(after.__v).to.equal((before.__v ?? 0) + 1);
        expect(after.rev).to.equal((before.rev ?? 0) + 1);
      });
    });

    it('softDeleteAgent: one conditional write, of a live chat of the org and the agent', async () => {
      const org = fx.newId(), user = fx.newId(), later = fx.newId();
      const s = await open(org, user, { sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      expect(await repo.softDeleteAgent(s._id, fx.newId(), user, 'ag'), 'another org').to.equal(null);
      expect(await repo.softDeleteAgent(s._id, org, user, 'other'), 'another agent').to.equal(null);
      const chat = await open(org, user);
      expect(await repo.softDeleteAgent(chat._id, org, user, 'ag'), 'a plain chat').to.equal(null);
      expect(await repo.softDeleteAgent(s._id, org, user, 'ag')).to.include({ isDeleted: true, deletedBy: user });
      // A second delete finds no live chat: it writes nothing and leaves who deleted it.
      expect(await repo.softDeleteAgent(s._id, org, later, 'ag'), 'a second delete').to.equal(null);
      expect((await repo.findById(s._id))!.deletedBy).to.equal(user);
    });

    it('softDeleteAgent: of concurrent deletes exactly one writes, so its caller alone enqueues the erasure', async () => {
      const org = fx.newId();
      const s = await open(org, fx.newId(), { sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      const by = [fx.newId(), fx.newId(), fx.newId(), fx.newId()];
      const results = await Promise.all(by.map((u) => repo.softDeleteAgent(s._id, org, u, 'ag')));
      const written = results.filter((r) => r !== null);
      expect(written, 'one delete wrote').to.have.length(1);
      expect((await repo.findById(s._id))!.deletedBy).to.equal(written[0]!.deletedBy);
    });

    it('countByProject and unlinkProject', async () => {
      const org = fx.newId(), user = fx.newId(), p1 = fx.newId(), p2 = fx.newId();
      const a = await open(org, user, { projectId: p1 });
      const b = await open(org, user, { projectId: p1 });
      const gone = await open(org, user, { projectId: p1 });
      await repo.softDelete(gone._id, actor(org, user));
      await open(org, user, { projectId: p2 });
      const counts = await repo.countByProject(org, user, [p1, p2]);
      expect(counts.get(p1)).to.equal(2);
      expect(counts.get(p2)).to.equal(1);
      // The default list guard's filter counts the same chats.
      const visible = { access: { kind: 'any' as const, owned: true, shareRows: false, projectIds: [p1, p2] } };
      expect([...(await repo.countByProject(org, user, [p1, p2], visible))]).to.have.deep.members([...counts]);
      expect(await repo.unlinkProject(p1)).to.have.members([a._id, b._id, gone._id]);
      expect((await repo.countByProject(org, user, [p1])).get(p1)).to.equal(undefined);
      expect((await repo.listByProject({ orgId: org, projectId: p2, userId: user, skip: 0, limit: 10 })).total).to.equal(1);
    });

    it('countByProject counts the chats the person can open: their own and the ones shared to the project', async () => {
      const org = fx.newId(), owner = fx.newId(), other = fx.newId(), project = fx.newId();
      await open(org, owner, { projectId: project, projectVisibility: 'private' });
      await open(org, other, { projectId: project, projectVisibility: 'private' });
      await open(org, other, { projectId: project, projectVisibility: 'project' });
      expect((await repo.countByProject(org, owner, [project])).get(project)).to.equal(2);
      expect((await repo.countByProject(org, other, [project])).get(project)).to.equal(2);
      expect((await repo.countByProject(org, fx.newId(), [project])).get(project)).to.equal(1);
    });

    it("countByProject leaves archived chats out, as the project's chat list does", async () => {
      const org = fx.newId(), user = fx.newId(), project = fx.newId();
      await open(org, user, { projectId: project });
      const archived = await open(org, user, { projectId: project });
      await repo.setArchived(CHAT, archived._id, org, { by: user });
      const visible = { access: { kind: 'any' as const, owned: true, shareRows: false, projectIds: [project] } };
      expect((await repo.countByProject(org, user, [project])).get(project)).to.equal(1);
      expect((await repo.countByProject(org, user, [project], visible)).get(project)).to.equal(1);
      await repo.setArchived(CHAT, archived._id, org, null);
      expect((await repo.countByProject(org, user, [project])).get(project)).to.equal(2);
    });

    it('bumpAclVersion moves the access version of the named sessions of the org, or is refused', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const bump = repo.bumpAclVersion(org, [s._id]);
      if (!fx.aclVersions) {
        await bump.then(() => expect.fail('expected a refusal'), (e: Error) => expect(e.message).to.match(/not kept/));
        return;
      }
      await bump;
      await repo.bumpAclVersion(org, [s._id]);
      await repo.bumpAclVersion(fx.newId(), [s._id]);
      await repo.bumpAclVersion(org, []);
      expect((await repo.findById(s._id) as { aclVersion?: number }).aclVersion).to.equal(2);
    });

    it('unlinkFromProject clears the link only while the chat still points at that project', async () => {
      const org = fx.newId(), user = fx.newId(), project = fx.newId(), elsewhere = fx.newId();
      const s = await open(org, user, { projectId: project, projectVisibility: 'project' });
      await repo.unlinkFromProject(org, s._id, elsewhere);
      expect(await repo.findById(s._id)).to.include({ projectId: project });
      await repo.unlinkFromProject(org, s._id, project);
      const after = await repo.findById(s._id);
      expect(after).to.not.have.property('projectId');
      expect(after).to.not.have.property('projectVisibility');
    });

    it('softDeleteByAgent deletes every user\'s live chats of that agent in the org only', async () => {
      const org = fx.newId(), other = fx.newId(), u1 = fx.newId(), u2 = fx.newId(), admin = fx.newId();
      const withAgent = (key: string) => ({ sessionType: 'agent' as const, agentKey: key, conversationSource: 'agent_chat' as const });
      const a1 = await open(org, u1, withAgent('ag'));
      const a2 = await open(org, u2, withAgent('ag'));
      const keep = await open(org, u1, withAgent('other'));
      const plain = await open(org, u1);
      const elsewhere = await open(other, u1, withAgent('ag'));
      const gone = await open(org, u1, withAgent('ag'));
      await repo.softDeleteAgent(gone._id, org, u1, 'ag');
      expect(await repo.softDeleteByAgent(org, 'ag', admin)).to.equal(2);
      for (const s of [a1, a2]) expect(await repo.findById(s._id)).to.include({ isDeleted: true, deletedBy: admin });
      const due = (await repo.listPurgeable(Number.MAX_SAFE_INTEGER, null, 10_000)).filter((r) => r.orgId === org);
      expect(due.map((r) => r.id)).to.include.members([a1._id, a2._id]);
      expect(await repo.findById(gone._id)).to.include({ deletedBy: u1 });
      for (const s of [keep, plain, elsewhere]) expect((await repo.findById(s._id))!.isDeleted).to.not.equal(true);
      expect(await repo.softDeleteByAgent(org, 'ag', admin)).to.equal(0);
      expect(await repo.softDeleteByAgent(org, '', admin)).to.equal(0);
      const byJob = await open(org, u2, withAgent('ag2'));
      expect(await repo.softDeleteByAgent(org, 'ag2', null)).to.equal(1);
      expect((await repo.findById(byJob._id))!.isDeleted).to.equal(true);
    });

    it('softDeleteByAgent leaves the chats it is told to keep', async () => {
      const org = fx.newId(), u1 = fx.newId(), admin = fx.newId();
      const withAgent = { sessionType: 'agent' as const, agentKey: 'ag', conversationSource: 'agent_chat' as const };
      const goes = await open(org, u1, withAgent);
      const stays = await open(org, u1, withAgent);
      expect(await repo.softDeleteByAgent(org, 'ag', admin, undefined, [stays._id, 'not-an-id'])).to.equal(1);
      expect((await repo.findById(goes._id))!.isDeleted).to.equal(true);
      expect((await repo.findById(stays._id))!.isDeleted).to.not.equal(true);
    });

    it('softDeleteByProject deletes every member\'s live chats of that project, private ones included', async () => {
      const org = fx.newId(), u1 = fx.newId(), u2 = fx.newId(), p1 = fx.newId(), p2 = fx.newId();
      const shared = await open(org, u1, { projectId: p1, projectVisibility: 'project' });
      const own = await open(org, u2, { projectId: p1, projectVisibility: 'private' });
      const keep = await open(org, u1, { projectId: p2 });
      const plain = await open(org, u1);
      expect(await repo.softDeleteByProject(org, p1, u1)).to.equal(2);
      for (const s of [shared, own]) expect(await repo.findById(s._id)).to.include({ isDeleted: true, deletedBy: u1 });
      const due = (await repo.listPurgeable(Number.MAX_SAFE_INTEGER, null, 10_000)).filter((r) => r.orgId === org);
      expect(due.map((r) => r.id)).to.include.members([shared._id, own._id]);
      for (const s of [keep, plain]) expect((await repo.findById(s._id))!.isDeleted).to.not.equal(true);
      expect((await repo.countByProject(org, u2, [p1])).get(p1)).to.equal(undefined);
      expect(await repo.softDeleteByProject(org, p1, u1)).to.equal(0);
    });

    it('softDeleteProjectSessions answers exactly the chats its own write took', async () => {
      const org = fx.newId(), other = fx.newId(), u1 = fx.newId(), u2 = fx.newId(), p1 = fx.newId(), p2 = fx.newId();
      const shared = await open(org, u1, { projectId: p1, projectVisibility: 'project' });
      const own = await open(org, u2, { projectId: p1, projectVisibility: 'private' });
      // Deleted before, by the same person: not this write's.
      const before = await open(org, u1, { projectId: p1, projectVisibility: 'project' });
      await repo.softDelete(before._id, actor(org, u1));
      await new Promise((r) => setTimeout(r, 5));
      // Moved out of the project before the write.
      const moved = await open(org, u1, { projectId: p1, projectVisibility: 'project' });
      await repo.unlinkFromProject(org, moved._id, p1);
      const keep = await open(org, u1, { projectId: p2 });
      const elsewhere = await open(other, u1, { projectId: p1 });

      const took = await repo.softDeleteProjectSessions(org, p1, u1);

      expect([...took].sort()).to.deep.equal([shared._id, own._id].sort());
      for (const s of [shared, own]) expect(await repo.findById(s._id)).to.include({ isDeleted: true, deletedBy: u1 });
      for (const s of [moved, keep, elsewhere]) expect((await repo.findById(s._id))!.isDeleted).to.not.equal(true);
      expect(await repo.softDeleteProjectSessions(org, p1, u1)).to.deep.equal([]);
      expect(await repo.softDeleteProjectSessions(org, 'not-an-id', u1)).to.deep.equal([]);

      // A deleter that is no id is refused: answering "none taken" would let the project go and leave its chats live.
      const kept = await open(org, u1, { projectId: p2 });
      const refused = await repo.softDeleteProjectSessions(org, p2, 'not-an-id').then(
        () => null,
        (error: unknown) => error,
      );
      expect(refused, 'the delete is refused').to.be.instanceOf(Error);
      expect(await repo.findById(kept._id)).to.include({ isDeleted: false });
    });

    it("softDeleteByOwner deletes the person's live chats dated as given, and nobody else's", async () => {
      const org = fx.newId(), u1 = fx.newId(), u2 = fx.newId();
      const mine = await open(org, u1);
      const theirs = await open(org, u2);
      expect(await repo.softDeleteByOwner(org, u1, 1_000)).to.equal(1);
      expect(await repo.findById(mine._id)).to.include({ isDeleted: true });
      const due = (await repo.listPurgeable(2_000, null, 10_000)).filter((r) => r.orgId === org);
      expect(due.map((r) => r.id)).to.deep.equal([mine._id]);
      expect((await repo.findById(theirs._id))!.isDeleted).to.not.equal(true);
      expect(await repo.softDeleteByOwner(org, u1, 1_000)).to.equal(0);
      const [kept, other] = [await open(org, u1), await open(org, u1)];
      expect(await repo.softDeleteByOwner(org, u1, 1_000, [kept._id]), 'but for one').to.equal(1);
      expect((await repo.findById(kept._id))!.isDeleted).to.not.equal(true);
      expect(await repo.findById(other._id)).to.include({ isDeleted: true });
    });
  });

  describe('run lease', () => {
    it('reserveRun lets exactly one of two racing requests win, the other waits then conflicts', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { status: 'Complete' });
      const results = await Promise.allSettled([
        repo.reserveRun(CHAT, s._id, actor(org, user), 300),
        repo.reserveRun(CHAT, s._id, actor(org, user), 300),
      ]);
      const won = results.filter((r) => r.status === 'fulfilled' && r.value);
      const lost = results.filter((r) => r.status === 'rejected');
      expect(won).to.have.length(1);
      expect(lost).to.have.length(1);
      expect(((lost[0] as PromiseRejectedResult).reason as Error).message).to.match(/still being generated/);
    });

    it("reserveRun takes an access policy's condition in place of the kind, as the lookup does: only the owner's own live chat still", async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId(), otherOrg = fx.newId();
      const asAgent = { status: 'Complete', sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' } as const;
      const s = await open(org, user, asAgent);
      const lookup = { editionFilter: { sessionType: 'agent' } };
      if (!fx.editionPolicies) {
        await Promise.resolve().then(() => repo.reserveRun(CHAT, s._id, actor(org, user), 10, lookup)).then(
          () => expect.fail('expected a refusal'),
          (e: Error) => expect(e.message).to.match(/not supported/),
        );
        return;
      }
      expect(await repo.reserveRun(CHAT, s._id, actor(org, user), 10), "the route's own kind").to.equal(null);
      // Neither for another person nor from another organization, whatever the condition names.
      const wide = { editionFilter: { ...lookup.editionFilter, orgId: org, userId: user } };
      expect(await repo.reserveRun(CHAT, s._id, actor(org, other), 10, wide), 'not the owner').to.equal(null);
      expect(await asOrg(otherOrg, user, () => repo.reserveRun(CHAT, s._id, actor(otherOrg, user), 10, wide)), 'another org').to.equal(null);
      const run = await repo.reserveRun(CHAT, s._id, actor(org, user), 10, lookup);
      expect(run).to.include({ sessionId: s._id, previousStatus: 'Complete' });
      await repo.releaseRun(run!);
      const gone = await open(org, user, asAgent);
      expect(await repo.softDeleteByOwner(org, user, Date.now(), [s._id])).to.equal(1);
      expect(await repo.reserveRun(CHAT, gone._id, actor(org, user), 10, { editionFilter: { ...lookup.editionFilter, isDeleted: true } }), 'deleted').to.equal(null);
    });

    it('releaseRun only acts for its own run; touchRun refreshes only the matching run', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { status: 'Complete' });
      const r = (await repo.reserveRun(CHAT, s._id, actor(org, user), 10))!;
      expect(r.previousStatus).to.equal('Complete');
      await repo.touchRun(s._id, 'someone-else');
      await repo.releaseRun({ ...r, runId: 'someone-else' });
      expect((await repo.findOwned(CHAT, s._id, actor(org, user)))!.status).to.equal('Inprogress');
      await repo.releaseRun(r);
      expect((await repo.findOwned(CHAT, s._id, actor(org, user)))!.status).to.equal('Complete');
    });

    it('holdRun is true for the run that took the chat last, whether it still answers or is done, until another takes it', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { status: 'Complete' });
      const first = (await repo.reserveRun(CHAT, s._id, actor(org, user), 300))!;
      expect(await repo.holdRun(first)).to.equal(true);
      await repo.releaseRun(first);
      expect(await repo.holdRun(first), 'done, and nobody came').to.equal(true);
      expect(await asOrg(fx.newId(), user, () => repo.holdRun(first)), 'another org').to.equal(false);
      const second = (await repo.reserveRun(CHAT, s._id, actor(org, user), 300))!;
      await repo.releaseRun(second);
      expect(await repo.holdRun(first), 'another run took it, and is done').to.equal(false);
      expect(await repo.holdRun(second)).to.equal(true);
      // Another write of the harness's fields leaves whose the chat is; a harness turn that pins it takes it.
      await repo.setHarnessFields(s._id, org, { lastActivityAt: Date.now() });
      expect(await repo.holdRun(second)).to.equal(true);
      await repo.setHarnessFields(s._id, org, { harnessVersion: 'durable-v1', status: 'Inprogress', lastActivityAt: Date.now() });
      expect(await repo.holdRun(second)).to.equal(false);
    });

    it('nobody takes the chat while a unit that holds its run is open', async function () {
      if (!fx.transactional) this.skip();
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { status: 'Complete' });
      const first = (await repo.reserveRun(CHAT, s._id, actor(org, user), 300))!;
      await repo.releaseRun(first);
      let next: Promise<RunReservation | null> | undefined;
      let answered = false;
      await fx.uow.run(async (tx) => {
        expect(await repo.holdRun(first, tx)).to.equal(true);
        // Another request: outside this unit, on a connection of its own.
        next ??= outsideUnit(() => repo.reserveRun(CHAT, s._id, actor(org, user), 5_000));
        const done = () => void (answered = true);
        next.then(done, done);
        await new Promise((resolve) => setTimeout(resolve, 200));
        expect(answered, 'it waits, neither let in nor refused').to.equal(false);
        expect(await repo.holdRun(first, tx), 'still held').to.equal(true);
      }, { org, user });
      const second = await next;
      expect(second, 'let in once the unit is done').to.include({ sessionId: s._id, previousStatus: 'Complete' });
      expect(await repo.holdRun(first)).to.equal(false);
      expect(await repo.holdRun(second!)).to.equal(true);
    });

    it('listIdleRuns finds the silent runs of chats and agents, never a live, durable, leased, ended or deleted one', async () => {
      const org = fx.newId(), user = fx.newId();
      const now = Date.now(), silent = now - 5 * 60_000;
      const dead = await open(org, user, { lastActivityAt: silent });
      const deadAgent = await open(org, user, { lastActivityAt: silent + 1, sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      await open(org, user, { lastActivityAt: silent, status: 'Complete' });
      await open(org, user, { lastActivityAt: silent, harnessVersion: 'durable-v1' });
      const gone = await open(org, user, { lastActivityAt: silent });
      await repo.softDelete(gone._id, actor(org, user));
      const alive = await open(org, user, { lastActivityAt: silent });
      await asOrg(org, user, () => repo.touchRun(alive._id));
      const found = (await repo.listIdleRuns(silent - 1000, now - 120_000, 10_000)).filter((r) => r.orgId === org);
      expect(found).to.deep.equal([
        { orgId: org, id: dead._id, userId: user, lastActivityAt: silent },
        { orgId: org, id: deadAgent._id, userId: user, lastActivityAt: silent + 1 },
      ]);
    });

    it('failInterruptedRun ends a dead run once, keeps the chat where it was, and lets the next message in', async () => {
      const org = fx.newId(), user = fx.newId();
      const at = Date.now() - 5 * 60_000;
      const s = await open(org, user, { lastActivityAt: at }, { ...userMsg('q'), authorUserId: user });
      const chat = { orgId: org, id: s._id, userId: user, lastActivityAt: at };
      const docStoreBefore = process.env.DOC_STORE;
      // The unit of work it opens is the configured store's; only PostgreSQL strips U+0000.
      process.env.DOC_STORE = fx.stripsNul ? 'postgres' : 'mongo';
      setConversationRepository(fx.unbound);
      try {
        await asOrg(org, user, async () => {
          expect(await failInterruptedRun({ ...chat, lastActivityAt: at - 1 }), 'showed life since').to.equal(false);
          expect(await failInterruptedRun(chat)).to.equal(true);
          expect(await failInterruptedRun(chat), 'already ended').to.equal(false);
        });
      } finally {
        setConversationRepository();
        if (docStoreBefore === undefined) delete process.env.DOC_STORE;
        else process.env.DOC_STORE = docStoreBefore;
      }
      const rows = (await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto);
      expect(rows.map((r) => r.messageType)).to.deep.equal(['user_query', 'error']);
      expect(rows[1]!.content).to.match(/interrupted before it finished/);
      expect(rows[1]).to.include({ requestedBy: user, inReplyTo: rows[0]!._id });
      const after = (await repo.findOwned(CHAT, s._id, actor(org, user)))!;
      expect(after).to.include({ status: 'Failed', lastActivityAt: at });
      expect(after.failReason).to.equal(rows[1]!.content);
      expect((await repo.reserveRun(CHAT, s._id, actor(org, user), 0))!.previousStatus).to.equal('Failed');
    });

    it('returns null for a session the user cannot write and reports a crashed run as Failed', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { lastActivityAt: Date.now() - 11 * 60 * 1000 });
      expect(await repo.reserveRun(CHAT, s._id, actor(org, fx.newId()), 10)).to.equal(null);
      expect((await repo.reserveRun(CHAT, s._id, actor(org, user), 10))!.previousStatus).to.equal('Failed');
    });
  });

  describe('messages', () => {
    it('racing appendMessages allocate disjoint, increasing seq blocks', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await Promise.all(Array.from({ length: 8 }, (_, i) => repo.appendMessages(s._id, org, [botMsg(`a${i}`), botMsg(`b${i}`)])));
      const rows = await repo.listMessages(s._id, { orgId: org });
      const seqs = rows.map((r) => r.dto.seq);
      expect(seqs).to.have.length(17);
      expect(new Set(seqs).size).to.equal(17);
      expect(seqs).to.deep.equal([...seqs].sort((a, b) => a - b));
      expect(await repo.countMessages(s._id, org)).to.equal(17);
    });

    it('listMessages: skip, limit, order, zero limit, other org', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await repo.appendMessages(s._id, org, [botMsg('2'), userMsg('3'), botMsg('4')]);
      const content = async (o: object) => (await repo.listMessages(s._id, { orgId: org, ...o })).map((r) => r.dto.content);
      expect(await content({})).to.deep.equal(['hi', '2', '3', '4']);
      expect(await content({ order: 'desc', limit: 2 })).to.deep.equal(['4', '3']);
      expect(await content({ skip: 1, limit: 2 })).to.deep.equal(['2', '3']);
      expect(await content({ limit: 0 })).to.deep.equal([]);
      expect(await repo.listMessages(s._id, { orgId: fx.newId() })).to.deep.equal([]);
    });

    it('listMessages: maxSeq keeps the rows up to that place, so a turn reads newest first from its answer', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await repo.appendMessages(s._id, org, [botMsg('2'), userMsg('3'), botMsg('4'), userMsg('5')]);
      const content = async (o: object) => (await repo.listMessages(s._id, { orgId: org, ...o })).map((r) => r.dto.content);
      expect(await content({ maxSeq: 4, order: 'desc', limit: 2 })).to.deep.equal(['4', '3']);
      expect(await content({ maxSeq: 3 })).to.deep.equal(['hi', '2', '3']);
      expect(await content({ maxSeq: 0 })).to.deep.equal([]);
      expect(await content({ maxSeq: 99, order: 'desc', limit: 1 })).to.deep.equal(['5']);
    });

    it('maxSeq as "no bound" (Number.MAX_SAFE_INTEGER) keeps every row, in lists and in the count', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await repo.appendMessages(s._id, org, [botMsg('2'), userMsg('3')]);
      const maxSeq = Number.MAX_SAFE_INTEGER;
      const content = async (o: object) => (await repo.listMessages(s._id, { orgId: org, ...o })).map((r) => r.dto.content);
      expect(await content({ maxSeq })).to.deep.equal(['hi', '2', '3']);
      expect(await content({ maxSeq, order: 'desc', limit: 2 })).to.deep.equal(['3', '2']);
      expect(await repo.countMessages(s._id, org, { maxSeq })).to.equal(3);
      expect((await repo.listLabelledAnswers(org, s._id, maxSeq)).map((r) => r.seq)).to.deep.equal([2]);
    });

    it('findLatestQuestionBefore: the newest question asked by then, in this session and org only', async () => {
      const org = fx.newId(), user = fx.newId();
      const t = (ms: number) => new Date(Date.UTC(2026, 0, 1) + ms);
      const s = await open(org, user, {}, { ...userMsg('q1'), createdAt: t(0), updatedAt: t(0) });
      const [, q2] = await repo.appendMessages(s._id, org, [
        { ...botMsg('a1'), createdAt: t(1000), updatedAt: t(1000) },
        { ...userMsg('q2'), createdAt: t(2000), updatedAt: t(2000) },
        { ...botMsg('a2'), createdAt: t(3000), updatedAt: t(3000) },
        { ...userMsg('q3'), createdAt: t(4000), updatedAt: t(4000) },
      ]);
      const q1 = (await repo.listMessages(s._id, { orgId: org, limit: 1 }))[0]!.dto._id;
      expect(await repo.findLatestQuestionBefore(s._id, org, t(3500))).to.equal(q2!._id);
      expect(await repo.findLatestQuestionBefore(s._id, org, t(2000))).to.equal(q2!._id);
      expect(await repo.findLatestQuestionBefore(s._id, org, t(1999))).to.equal(q1);
      expect(await repo.findLatestQuestionBefore(s._id, org, t(-1))).to.equal(null);
      expect(await repo.findLatestQuestionBefore(s._id, fx.newId(), t(9000))).to.equal(null);
      expect(await repo.findLatestQuestionBefore(fx.newId(), org, t(9000))).to.equal(null);
    });

    it('findAnswers: the answer right after each question, none when another question comes first, never another org\'s', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, userMsg('q1'));
      const [a1, q2, q3, a3a, , q4] = await repo.appendMessages(s._id, org, [
        botMsg('a1'),
        userMsg('q2'),
        userMsg('q3'),
        botMsg('a3'),
        botMsg('a3 again'),
        userMsg('q4'),
      ]);
      const q1 = (await repo.listMessages(s._id, { orgId: org, limit: 1 }))[0]!.dto._id;
      const ids = [q1, q2!._id, q3!._id, q4!._id, a1!._id, fx.newId(), 'not-an-id'];
      expect([...(await repo.findAnswers(s._id, org, ids))].sort()).to.deep.equal(
        [[q1, a1!._id], [q3!._id, a3a!._id]].sort(),
      );
      expect((await repo.findAnswers(s._id, fx.newId(), ids)).size).to.equal(0);
      expect((await repo.findAnswers(fx.newId(), org, ids)).size).to.equal(0);
      expect((await repo.findAnswers(s._id, org, [])).size).to.equal(0);
    });

    it('findAnswers takes at most MAX_ANSWER_LOOKUP ids a call', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [a] = await repo.appendMessages(s._id, org, [botMsg('a')]);
      const q = (await repo.listMessages(s._id, { orgId: org, limit: 1 }))[0]!.dto._id;
      const padding = Array.from({ length: MAX_ANSWER_LOOKUP }, () => fx.newId());
      expect((await repo.findAnswers(s._id, org, [q, ...padding])).get(q)).to.equal(a!._id);
      expect((await repo.findAnswers(s._id, org, [...padding, q])).size).to.equal(0);
    });

    it('is read per session: two sessions never share a read', async () => {
      const org = fx.newId(), user = fx.newId();
      const a = await open(org, user, {}, userMsg('A'));
      const b = await open(org, user, {}, userMsg('B'));
      expect((await repo.listMessages(a._id, { orgId: org })).map((r) => r.dto.content)).to.deep.equal(['A']);
      expect((await repo.listMessages(b._id, { orgId: org })).map((r) => r.dto.content)).to.deep.equal(['B']);
    });

    it('listMessagesOfSessions returns each listed session\'s messages, oldest first, like one listMessages per session', async () => {
      const org = fx.newId(), user = fx.newId();
      const a = await open(org, user, {}, userMsg('A1'));
      const b = await open(org, user, {}, userMsg('B1'));
      const other = await open(fx.newId(), user, {}, userMsg('other org'));
      await repo.appendMessages(a._id, org, [botMsg('A2')]);
      await repo.appendMessages(b._id, org, [botMsg('B2')]);
      const grouped = await repo.listMessagesOfSessions([a._id, b._id, other._id], { orgId: org });
      expect([...grouped.keys()].sort()).to.deep.equal([a._id, b._id].sort());
      for (const s of [a, b]) {
        const single = await repo.listMessages(s._id, { orgId: org });
        expect(grouped.get(s._id)).to.deep.equal(single);
      }
      expect((await repo.listMessagesOfSessions([], { orgId: org })).size).to.equal(0);
      // Only the messages at the places asked for, of that org.
      const places = [{ sessionId: a._id, fromSeq: 2, toSeq: 9 }, { sessionId: other._id, fromSeq: 1, toSeq: 9 }];
      const at = await repo.listMessagesOfSessions([a._id, b._id, other._id], { orgId: org, places });
      expect([...at].map(([id, rows]) => [id, rows.map((row) => row.dto.content)])).to.deep.equal([[a._id, ['A2']]]);
      expect((await repo.listMessagesOfSessions([a._id], { orgId: org, places: [] })).size).to.equal(0);
    });

    it('populates citations on request and leaves ids otherwise', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [cit] = await repo.createCitations([{ content: 'c', chunkIndex: 1, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId: 'rec', recordName: 'n', origin: 'o' } }]);
      await repo.appendMessages(s._id, org, [botMsg('a', { citations: [{ citationId: cit!._id, relevanceScore: 0.5 }] })]);
      const plain = (await repo.listMessages(s._id, { orgId: org })).pop()!.dto;
      expect(plain.citations![0]!.citationId).to.equal(cit!._id);
      const pop = (await repo.listMessages(s._id, { orgId: org, withCitations: true })).pop()!.dto;
      const populated = pop.citations![0]!.citationId as unknown as { _id: string; content: string; metadata: { recordId: string } };
      expect(populated._id).to.equal(cit!._id);
      expect(populated.content).to.equal('c');
      expect(populated).to.not.have.property('__v');
      const refs = await repo.listAttachmentsAndCitedRecords(s._id);
      const cited = refs.flatMap((r) => r.citations ?? []).map((c) => (c.citationId as { metadata?: { recordId?: string } }).metadata?.recordId);
      expect(cited).to.include('rec');
    });

    it('listAttachmentsAndCitedRecords says who each message names', async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const s = await open(org, user);
      await repo.appendMessages(s._id, org, [
        { ...userMsg('plain'), attachments: [{ recordId: 'r1' }] } as NewMessage,
        { ...userMsg('sent'), attachments: [{ recordId: 'r2' }], senderId: other } as NewMessage,
        { ...userMsg('written'), attachments: [{ recordId: 'r3' }], authorUserId: other } as NewMessage,
        botMsg('asked', { requestedBy: other }),
      ]);
      const rows = (await repo.listAttachmentsAndCitedRecords(s._id)).slice(-4);
      expect(rows.map(({ messageType, senderId, authorUserId, requestedBy }) => ({ messageType, senderId, authorUserId, requestedBy }))).to.deep.equal([
        { messageType: 'user_query', senderId: undefined, authorUserId: undefined, requestedBy: undefined },
        { messageType: 'user_query', senderId: other, authorUserId: undefined, requestedBy: undefined },
        { messageType: 'user_query', senderId: undefined, authorUserId: other, requestedBy: undefined },
        { messageType: 'bot_response', senderId: undefined, authorUserId: undefined, requestedBy: other },
      ]);
    });

    it('listAttachmentsAndCitedRecords says who added a file to a question, where it is noted', async () => {
      const org = fx.newId(), user = fx.newId(), editor = fx.newId();
      const s = await open(org, user);
      const [question] = await repo.appendMessages(s._id, org, [{ ...userMsg('q'), attachments: [{ recordId: 'r1' }] } as NewMessage]);
      const stored = async () => (await repo.listAttachmentsAndCitedRecords(s._id)).at(-1)!;
      expect(await stored()).to.not.have.property('filesPutBy');
      await repo.updateUserQueryContent(question!._id, org, s._id, 'edited', { attachments: ['r1', 'r2'].map((recordId) => ({ recordId, recordName: 'f' })), putBy: editor });
      // Only the added file is noted: one without a note counts for the question's author.
      expect((await stored()).filesPutBy!.map(({ recordId, userId }) => ({ recordId, userId }))).to.deep.equal([{ recordId: 'r2', userId: editor }]);
      expect((await repo.listMessages(s._id, { orgId: org })).pop()!.dto).to.not.have.property('filesPutBy');
    });

    it('replaceMessage keeps id and seq; deleteMessages and appendFeedback', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [a, b] = await repo.appendMessages(s._id, org, [botMsg('old', { feedback: [] }), botMsg('x')]);
      const rep = await repo.replaceMessage(a!._id, org, botMsg('new'));
      expect(rep).to.include({ _id: a!._id, seq: a!.seq, content: 'new' });
      expect(await repo.replaceMessage(fx.newId(), org, botMsg('n'))).to.equal(null);
      const fb = await repo.appendFeedback(a!._id, org, { isHelpful: true, timestamp: 1 });
      expect(fb!.feedback).to.have.length(1);
      expect(await repo.findMessage(s._id, org, a!._id)).to.include({ _id: a!._id });
      expect(await repo.findMessage(s._id, fx.newId(), a!._id)).to.equal(null);
      expect(await repo.deleteMessages([b!._id], org)).to.equal(1);
      expect(await repo.deleteMessages([], org)).to.equal(0);
    });

    describe('CIT-3b: a citation erased takes its verification row with it', () => {
      const verified = (citationId: string): CitationVerificationResult => ({
        citationId, status: 'verified', verifiedRevision: 'r1', checks: [], policy: { mode: 'on_event', maxAgeMs: null },
      });
      const verify = async (org: string, ...ids: string[]) => {
        for (const id of ids) expect(await fx.verifications.recordVerification(org, verified(id), unverified(id, 'on_event'))).to.equal(true);
      };
      const rowsOf = async (org: string, ids: string[]) => [...(await fx.verifications.getVerifications(org, ids)).keys()].sort();
      const cite = (org: string, n: number) =>
        repo.createCitations(Array.from({ length: n }, (_, i) => ({
          content: `c${i}`, chunkIndex: i, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId: 'r', recordName: 'n', origin: 'o' },
        })));

      it('deleteMessages and deleteCitations: the rows of erased citations go; one another chat still names, and another org\'s, stay', async () => {
        const org = fx.newId(), user = fx.newId(), other = fx.newId();
        const [c1, c2, c3] = (await cite(org, 3)).map((c) => c._id);
        const s1 = await open(org, user);
        const s2 = await open(org, user);
        const [m1] = await repo.appendMessages(s1._id, org, [botMsg('a', { citations: [{ citationId: c1! }, { citationId: c3! }] })]);
        await repo.appendMessages(s2._id, org, [botMsg('b', { citations: [{ citationId: c3! }] })]);
        await verify(org, c1!, c2!, c3!);
        await verify(other, c1!);

        expect(await repo.deleteMessages([m1!._id], org)).to.equal(1);
        expect(await rowsOf(org, [c1!, c2!, c3!])).to.deep.equal([c2!, c3!].sort());
        expect(await repo.deleteCitations([c2!], org)).to.equal(1);
        expect(await rowsOf(org, [c1!, c2!, c3!])).to.deep.equal([c3!]);
        expect(await rowsOf(other, [c1!])).to.deep.equal([c1!]);
      });

      it('hardDeleteTemporary deletes no citation of another org, whatever its messages name', async () => {
        const org = fx.newId(), user = fx.newId(), other = fx.newId();
        const [theirs] = (await cite(other, 1)).map((c) => c._id);
        const s = await open(org, user, { isTemporary: true, expiresAt: new Date(Date.now() + 60_000) });
        await repo.appendMessages(s._id, org, [botMsg('a', { citations: [{ citationId: theirs! }] })]);
        await verify(other, theirs!);
        expect(await repo.hardDeleteTemporary(s._id, actor(org, user))).to.not.equal(null);
        expect((await repo.getCitations([theirs!], other)).map((c) => c._id)).to.deep.equal([theirs]);
        expect(await rowsOf(other, [theirs!])).to.deep.equal([theirs]);
      });

      it('hardDeleteTemporary keeps a citation another chat still names, and its row', async () => {
        const org = fx.newId(), user = fx.newId();
        const [own, shared] = (await cite(org, 2)).map((c) => c._id);
        const temporary = await open(org, user, { isTemporary: true, expiresAt: new Date(Date.now() + 60_000) });
        await repo.appendMessages(temporary._id, org, [botMsg('a', { citations: [{ citationId: own! }, { citationId: shared! }] })]);
        const other = await open(org, user);
        await repo.appendMessages(other._id, org, [botMsg('b', { citations: [{ citationId: shared! }] })]);
        await verify(org, own!, shared!);
        expect(await repo.hardDeleteTemporary(temporary._id, actor(org, user))).to.not.equal(null);
        expect((await repo.getCitations([own!, shared!], org)).map((c) => c._id)).to.deep.equal([shared]);
        expect(await rowsOf(org, [own!, shared!])).to.deep.equal([shared]);
      });

      it('hardDeleteTemporary: the rows of the purged chat\'s citations go with it', async () => {
        const org = fx.newId(), user = fx.newId();
        const [c1, c2] = (await cite(org, 2)).map((c) => c._id);
        const s = await open(org, user, { isTemporary: true, expiresAt: new Date(Date.now() + 60_000) });
        await repo.appendMessages(s._id, org, [botMsg('a', { citations: [{ citationId: c1! }] })]);
        await verify(org, c1!, c2!);

        expect(await repo.hardDeleteTemporary(s._id, actor(org, user))).to.not.equal(null);
        expect(await rowsOf(org, [c1!, c2!])).to.deep.equal([c2!]);
      });
    });

    it('deleteMessages given a session deletes only that session’s rows', async () => {
      const org = fx.newId(), user = fx.newId();
      const s1 = await open(org, user);
      const s2 = await open(org, user);
      const [a] = await repo.appendMessages(s1._id, org, [botMsg('a')]);
      const [b] = await repo.appendMessages(s2._id, org, [botMsg('b')]);
      expect(await repo.deleteMessages([a!._id, b!._id], org, undefined, s1._id)).to.equal(1);
      expect(await repo.findMessage(s2._id, org, b!._id)).to.include({ _id: b!._id });
      expect(await repo.deleteMessages([b!._id], org, undefined, s1._id)).to.equal(0);
    });

    it('updateUserQueryContent drops a reply\'s option ids with its old words, and keeps them while the words stay', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const ids = [{ questionUuid: 'q-1', optionIds: ['opt-a'] }];
      const [q] = await repo.appendMessages(s._id, org, [{ ...userMsg('User selections:\n1. "Which?" → A'), answers: ids } as never, botMsg('answer')]);
      const stored = async () => (await repo.findMessage(s._id, org, q!._id)) as { answers?: unknown } | null;
      expect((await stored())!.answers).to.deep.equal(ids);
      await repo.updateUserQueryContent(q!._id, org, s._id, null, { attachments: [{ recordId: 'rec-1', recordName: 'a.pdf' }], putBy: user });
      expect((await stored())!.answers, 'files only').to.deep.equal(ids);
      await repo.updateUserQueryContent(q!._id, org, s._id, 'User selections:\n1. "Which?" → A');
      expect((await stored())!.answers, 'the same words').to.deep.equal(ids);
      await repo.updateUserQueryContent(q!._id, org, s._id, 'User selections:\n1. "Which?" → B');
      expect((await stored())!.answers, 'new words').to.equal(undefined);
    });

    it('updateUserQueryContent stores new words with their own open-card decision, and drops the old one', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [q] = await repo.appendMessages(s._id, org, [{ ...userMsg('the European one'), openCardReply: true } as never, botMsg('answer')]);
      const decision = async () => ((await repo.findMessage(s._id, org, q!._id)) as { openCardReply?: unknown } | null)!.openCardReply;
      await repo.updateUserQueryContent(q!._id, org, s._id, 'the European one', undefined, undefined, undefined, { openCardReply: false });
      expect(await decision(), 'the same words').to.equal(true);
      await repo.updateUserQueryContent(q!._id, org, s._id, 'the Asian one', undefined, undefined, undefined, { openCardReply: false });
      expect(await decision(), 'decided now').to.equal(false);
      await repo.updateUserQueryContent(q!._id, org, s._id, 'the African one');
      expect(await decision(), 'nothing to decide').to.equal(undefined);
    });

    it('updateUserQueryContent rewrites a question’s text, and its files only when given', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const other = await open(org, user);
      const [q1, answer] = await repo.appendMessages(s._id, org, [
        { ...userMsg('old'), attachments: [{ recordId: 'rec-1', recordName: 'a.pdf' } as never] },
        botMsg('answer'),
      ]);
      const text = await repo.updateUserQueryContent(q1!._id, org, s._id, 'new');
      expect(text).to.include({ _id: q1!._id, seq: q1!.seq, content: 'new', messageType: 'user_query' });
      expect(text!.attachments).to.have.length(1);
      const files = await repo.updateUserQueryContent(q1!._id, org, s._id, 'newer', { attachments: [{ recordId: 'rec-2', recordName: 'b.pdf' }], putBy: user });
      expect(files!.attachments!.map((f) => f.recordId)).to.deep.equal(['rec-2']);
      // No text given: the files change and the words stay as they are stored, at the version they have.
      const revOf = async () => (await asOrg(org, user, () => repo.currentPartVersions(org, [q1!._id])))[0]!.contentRev;
      expect(await revOf(), 'two new texts').to.equal(2);
      const filesOnly = await repo.updateUserQueryContent(q1!._id, org, s._id, null, { attachments: [{ recordId: 'rec-3', recordName: 'c.pdf' }], putBy: user });
      expect(filesOnly).to.include({ content: 'newer' });
      expect(filesOnly!.attachments!.map((f) => f.recordId)).to.deep.equal(['rec-3']);
      expect(await revOf()).to.equal(2);
      const cleared = await repo.updateUserQueryContent(q1!._id, org, s._id, 'newer', { attachments: [], putBy: user });
      expect(cleared!.attachments).to.have.length(0);
      // Not a question, another session's id, or another org: nothing matches.
      expect(await repo.updateUserQueryContent(answer!._id, org, s._id, 'x')).to.equal(null);
      expect(await repo.updateUserQueryContent(q1!._id, org, other._id, 'x')).to.equal(null);
      expect(await repo.updateUserQueryContent(q1!._id, fx.newId(), s._id, 'x')).to.equal(null);
      expect((await repo.findMessage(s._id, org, q1!._id))!.content).to.equal('newer');
    });

    it('findOpeningMessage reads a chat\'s first question and its filters as stored, in the chat\'s own org', async () => {
      const org = fx.newId(), user = fx.newId();
      const filters = { records: [{ id: 'rec-1', name: 'plan.pdf', nodeType: 'record', connector: 'KB', mentioned: true }] };
      const s = await open(org, user, {}, { ...userMsg('first question'), appliedFilters: filters });
      await repo.appendMessages(s._id, org, [botMsg('answer'), userMsg('second question')]);
      const [stored] = await repo.listMessages(s._id, { orgId: org, limit: 1 });
      expect(stored!.dto.appliedFilters?.records).to.have.length(1);
      expect(await repo.findOpeningMessage(s._id, org)).to.deep.equal({ content: 'first question', appliedFilters: stored!.dto.appliedFilters });
      expect(await repo.findOpeningMessage(s._id, fx.newId())).to.equal(null);
      expect(await repo.findOpeningMessage(fx.newId(), org)).to.equal(null);
      const silent = await repo.createSession({ orgId: org, userId: user, initiator: user, title: 'no question', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' });
      await repo.appendMessages(silent._id, org, [botMsg('a greeting')]);
      expect(await repo.findOpeningMessage(silent._id, org)).to.equal(null);
    });

    it('a message sent without a scope stores none, and one sent with empty lists keeps them empty', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, userMsg('no scope'));
      await repo.appendMessages(s._id, org, [{ ...userMsg('nothing selected'), appliedFilters: { apps: [], kb: [] } }]);
      const rows = await repo.listMessages(s._id, { orgId: org, limit: 10 });
      const absent = rows.find((r) => r.dto.content === 'no scope')!.dto;
      const empty = rows.find((r) => r.dto.content === 'nothing selected')!.dto;
      // Absent reads back as the agent's own knowledge; empty lists as every source switched off.
      expect(absent.appliedFilters ?? null).to.equal(null);
      expect(empty.appliedFilters?.apps).to.deep.equal([]);
      expect(empty.appliedFilters?.kb).to.deep.equal([]);
      expect(await repo.findOpeningMessage(s._id, org)).to.deep.equal({ content: 'no scope' });
    });

    it('a list a scope left out stays absent, next to the lists it sent', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, { ...userMsg('one collection'), appliedFilters: { kb: [{ id: 'kb-1' }] } });
      await repo.appendMessages(s._id, org, [{ ...userMsg('no apps'), appliedFilters: { apps: [], kb: [{ id: 'kb-2' }] } }]);
      const rows = await repo.listMessages(s._id, { orgId: org, limit: 10 });
      const partial = rows.find((r) => r.dto.content === 'one collection')!.dto.appliedFilters as Record<string, unknown>;
      const explicit = rows.find((r) => r.dto.content === 'no apps')!.dto.appliedFilters as Record<string, unknown>;
      // Absent `apps` is the agent's own apps; `[]` is none.
      expect(partial).to.deep.equal({ kb: [{ id: 'kb-1' }] });
      expect(explicit).to.deep.equal({ apps: [], kb: [{ id: 'kb-2' }] });
    });

    it('keeps the tools an answer ran without through append, replace and read; an answer with none has no field', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const tool = { kind: 'mcp', instanceId: 'jira-1', displayName: 'Jira', problem: 'not_authenticated', sharedCredential: false, userCanConnect: true } as const;
      const [a, none] = await repo.appendMessages(s._id, org, [botMsg('a', { unavailableTools: [tool] }), botMsg('b')]);
      expect(a!.unavailableTools).to.deep.equal([tool]);
      expect(none).to.not.have.property('unavailableTools');
      const [, read] = await repo.listMessages(s._id, { orgId: org });
      expect(read!.dto.unavailableTools).to.deep.equal([tool]);
      const swapped = { ...tool, instanceId: 'slack-1', displayName: 'Slack', problem: 'not_configured' } as const;
      const rep = await repo.replaceMessage(a!._id, org, botMsg('a2', { unavailableTools: [swapped] }));
      expect(rep!.unavailableTools).to.deep.equal([swapped]);
      expect((await repo.findMessage(s._id, org, a!._id))!.unavailableTools).to.deep.equal([swapped]);
    });

    it('a NUL character in message text is stored as written', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [m] = await repo.appendMessages(s._id, org, [botMsg('a\u0000b')]);
      expect(m!.content).to.equal(fx.stripsNul ? 'ab' : 'a\u0000b');
    });
  });

  describe('answer shares', () => {
    const ask = (by: string, ver: string) => ({ by, at: new Date(), ver, state: 'open' as const, memberSince: `direct:${by}` });
    /** An answer of `asker` in a new chat, with its version. */
    const answerOf = async (org: string, asker: string) => {
      const s = await open(org, asker);
      const [a] = (await repo.appendMessages(s._id, org, [botMsg('The launch is on the 3rd.', { requestedBy: asker } as never)])) as [MessageDto];
      return { ref: { orgId: org, sessionId: s._id, messageId: a._id }, ver: a.labelVer as string | undefined };
    };
    const shareOf = async (org: string, messageId: string) => {
      const row = (await repo.listMessageLabels(org, [messageId])).get(messageId);
      const consent = row?.consent as { by?: unknown; scope?: unknown } | undefined;
      const people = ((row?.consentTo ?? []) as Array<{ userId: unknown }>).map((e) => String(e.userId));
      return consent ? { by: String(consent.by), scope: consent.scope, people } : null;
    };

    it('the reader check reads the share, whom it covers, who asked and the run that wrote it; a replaced version keeps its share and run in its archive, and its asks go', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId();
      const s = await open(org, dana);
      const [a] = (await repo.appendMessages(s._id, org, [botMsg('One.', { requestedBy: dana, runId: 'run-1' } as never)])) as [MessageDto];
      const ref = { orgId: org, sessionId: s._id, messageId: a._id };
      const ver = a.labelVer as string;
      expect(await repo.listShareMarks(org, [s._id]), 'not shared yet').to.deep.equal([]);
      expect(await repo.addShareRequest(ref, ver, ask(bob, ver), null)).to.equal(true);
      const toBob = { by: dana, at: new Date(), ver, scope: 'people' as const };
      expect(await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent: toBob, consentTo: [{ userId: bob, memberSince: 'direct:1' }], covers: [bob] })).to.deep.equal([bob]);
      const row = (await repo.listMessageLabels(org, [a._id])).get(a._id)!;
      expect(row).to.include({ requestedBy: dana, runId: 'run-1' });
      expect(await shareOf(org, a._id)).to.deep.equal({ by: dana, scope: 'people', people: [bob] });
      expect(((await repo.findMessage(s._id, org, a._id)) as { consent?: object } | null)!.consent, 'the share is on the row as read').to.include({ ver, scope: 'people' });
      const marks = await repo.listShareMarks(org, [s._id]);
      expect(marks.map((m) => [m._id, m.sessionId, m.labelVer, (m.consent as { ver?: string }).ver])).to.deep.equal([[a._id, s._id, ver, ver]]);
      expect(await repo.listShareMarks(fx.newId(), [s._id]), 'another org').to.deep.equal([]);

      const [b] = [await repo.replaceMessage(a._id, org, botMsg('Two.', { requestedBy: dana, runId: 'run-2' } as never))];
      const next = b!.labelVer as string;
      const replaced = (await repo.listMessageLabels(org, [a._id])).get(a._id)!;
      expect(replaced.consent ?? null, 'the new version is not shared').to.equal(null);
      expect(replaced.consentTo ?? [], 'nor names anyone').to.deep.equal([]);
      const archived = (replaced.labelHistory ?? []) as Array<{ ver?: string; runId?: string; consent?: { scope?: string }; consentTo?: unknown[] }>;
      expect(archived.map((e) => [e.ver, e.runId, e.consent?.scope, e.consentTo?.length])).to.deep.equal([[ver, 'run-1', 'people', 1]]);
      expect(await repo.closeShareRequests(ref, { ver, state: 'dismissed' }), 'the asks went with their version').to.deep.equal([]);
      const kept = await repo.listShareMarks(org, [s._id]);
      expect(kept.map((m) => [m._id, m.labelVer, m.consent ?? null, (m.labelHistory ?? []).map((e) => e.ver)])).to.deep.equal([[a._id, next, null, [ver]]]);

      const byRun = async (run: string) => (await repo.listMessagesOfRuns(org, [s._id], [run])).map((r) => r._id);
      expect(await byRun('run-2'), 'the run of its current version').to.deep.equal([a._id]);
      expect(await byRun('run-1'), 'the run of an archived version').to.deep.equal([a._id]);
      const [found] = await repo.listMessagesOfRuns(org, [s._id], ['run-1']);
      expect(found).to.include({ requestedBy: dana, runId: 'run-2', labelVer: next });
      expect(await repo.listMessagesOfRuns(fx.newId(), [s._id], ['run-1']), 'another org').to.deep.equal([]);
    });

    it('the reader check reads what an answer read and was given as it was stored, and nothing for another org', async () => {
      const org = fx.newId(), dana = fx.newId();
      const s = await open(org, dana);
      const sources = {
        sourcesRead: { recordIds: ['rec-1'], complete: true, asAgent: true },
        sourcesGiven: { recordIds: ['rec-2'], read: ['rec-3'], asAgents: [{ agentKey: 'agent-1', recordIds: ['rec-2'], read: ['rec-3'] }], complete: true },
      };
      const [a, b] = (await repo.appendMessages(s._id, org, [botMsg('One.', { requestedBy: dana, ...sources } as never), botMsg('Two.', { requestedBy: dana } as never)])) as [MessageDto, MessageDto];
      const rows = await repo.listMessageLabels(org, [a._id, b._id]);
      expect(rows.get(a._id)).to.deep.include(sources);
      expect(rows.get(b._id)).to.not.have.any.keys('sourcesRead', 'sourcesGiven');
      expect((await repo.listMessageLabels(fx.newId(), [a._id])).size, 'another org').to.equal(0);
    });

    it('an ask is added once per person and version, never to a version that moved on', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId(), carol = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null)).to.equal(true);
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null), 'the same person again').to.equal(false);
      expect(await repo.addShareRequest(ref, ver, ask(carol, v), null)).to.equal(true);
      expect(await repo.addShareRequest(ref, 'another-version', ask(fx.newId(), 'another-version'), null), 'the answer moved on').to.equal(false);
      expect(await repo.addShareRequest({ ...ref, orgId: fx.newId() }, ver, ask(fx.newId(), v), null), 'another org').to.equal(false);
    });

    it('one more ask after each share that answered theirs stops: held to the share it was decided on, and one however many arrive', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      const shareWithBob = () =>
        repo.setAnswerConsent(ref, {
          labelVer: ver,
          expected: null,
          consent: { by: dana, at: new Date(), ver: v, scope: 'people' },
          consentTo: [{ userId: bob, memberSince: `direct:${bob}` }],
          covers: [bob],
        });
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null)).to.equal(true);
      expect(await shareWithBob()).to.deep.equal([bob]);
      await repo.clearAnswerConsent(ref);
      // Decided on the row read after the stop, written after a new share: that share is not the one read, so nothing is added.
      await shareWithBob();
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null), 'a share since').to.equal(false);
      await repo.clearAnswerConsent(ref);
      const together = await Promise.all([1, 2, 3, 4, 5].map(() => repo.addShareRequest(ref, ver, ask(bob, v), null)));
      expect(together.filter(Boolean), 'five at once after the stop').to.have.length(1);
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null), 'a double click').to.equal(false);
      // Answered by a share with everyone, and stopped again: one more.
      const everyone = { by: dana, at: new Date(), ver: v, scope: 'everyone' as const };
      expect(await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent: everyone, covers: 'everyone' })).to.deep.equal([bob]);
      await repo.clearAnswerConsent(ref);
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null)).to.equal(true);
    });

    it('an open ask of theirs leaves nothing to add, stop or no stop; a dismissed one leaves them free to ask again; one decided on a share with someone else is added while that share stands', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId(), carol = fx.newId(), erin = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      const shareWith = async (who: string) => {
        const consent = { by: dana, at: new Date(), ver: v, scope: 'people' as const };
        await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent, consentTo: [{ userId: who, memberSince: `direct:${who}` }], covers: [who] });
        return consent;
      };
      await repo.addShareRequest(ref, ver, ask(bob, v), null);
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null), 'open').to.equal(false);
      await repo.closeShareRequests(ref, { ver: v, state: 'dismissed' });
      // Declined: they may ask again, as the first time, and one however many arrive.
      const again = await Promise.all([1, 2, 3].map(() => repo.addShareRequest(ref, ver, ask(bob, v), null)));
      expect(again.filter(Boolean), 'dismissed, then three at once').to.have.length(1);
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null), 'open again').to.equal(false);
      await repo.addShareRequest(ref, ver, ask(carol, v), null);
      await shareWith(carol);
      await repo.clearAnswerConsent(ref);
      const toErin = await shareWith(erin);
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), toErin), 'open, whatever the share').to.equal(false);
      expect(await repo.addShareRequest(ref, ver, ask(carol, v), toErin), 'decided on the share with Erin, which still stands').to.equal(true);
    });

    it('closing asks changes only the open ones named, and answers whose they were', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId(), carol = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      for (const who of [bob, carol]) await repo.addShareRequest(ref, ver, ask(who, v), null);
      expect(await repo.closeShareRequests(ref, { ver: v, state: 'dismissed', by: [bob] })).to.deep.equal([bob]);
      expect(await repo.closeShareRequests(ref, { ver: v, state: 'dismissed', by: [bob] }), 'already closed').to.deep.equal([]);
      expect(await repo.closeShareRequests(ref, { ver: 'another-version', state: 'dismissed' }), 'another version').to.deep.equal([]);
      expect(await repo.closeShareRequests(ref, { ver: v, state: 'dismissed' })).to.deep.equal([carol]);
    });

    it('a quiet close returns the asks it closes, and a repeated close returns none', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      await repo.addShareRequest(ref, ver, ask(bob, v), null);
      const before = await fx.stampsOf?.(ref);
      expect(await repo.closeShareRequests(ref, { ver: v, state: 'dismissed', by: [bob], quiet: true })).to.deep.equal([bob]);
      if (fx.stampsOf) expect(await fx.stampsOf(ref), 'a quiet close moves no stamp').to.deep.equal(before);
      expect(await repo.closeShareRequests(ref, { ver: v, state: 'dismissed', by: [bob] }), 'already closed').to.deep.equal([]);
    });

    it('asks made in another membership than the one given are closed as void, and no others; their sender may ask again', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId(), carol = fx.newId(), erin = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      const undated = { by: erin, at: new Date(), ver: v, state: 'open' as const };
      for (const request of [ask(bob, v), ask(carol, v), undated]) await repo.addShareRequest(ref, ver, request, null);
      const close = (who: string, notSince: string | null) => repo.closeShareRequests(ref, { ver: v, state: 'void', by: [who], notSince });
      expect(await close(bob, `direct:${bob}`), 'the membership it was made in').to.deep.equal([]);
      expect(await close(bob, 'direct:later')).to.deep.equal([bob]);
      expect(await close(bob, 'direct:later'), 'already void').to.deep.equal([]);
      expect(await close(carol, null), 'no row dates the membership of now').to.deep.equal([carol]);
      expect(await close(erin, 'direct:later'), 'an ask with no membership').to.deep.equal([]);
      expect(await repo.addShareRequest(ref, ver, ask(bob, v), null), 'asked again').to.equal(true);
      expect((await repo.closeShareRequests(ref, { ver: v, state: 'dismissed' })).sort()).to.deep.equal([bob, erin].sort());
    });

    it("the shares an answer's earlier versions keep end: all of them, one person's or one version's; the current one is not theirs", async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId();
      const label = {
        v: 5, ver: '', contentHash: '', parents: [], complete: true, tagset: 1, pub: false,
        direct: { records: [], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
      };
      const version = (content: string) => botMsg(content, { requestedBy: dana, provenance: label } as never);
      const s = await open(org, dana);
      const [a] = (await repo.appendMessages(s._id, org, [version('One.')])) as [MessageDto];
      const ref = { orgId: org, sessionId: s._id, messageId: a._id };
      const history = async () =>
        (((await repo.listMessageLabels(org, [a._id])).get(a._id)?.labelHistory ?? []) as Array<{ ver?: string; consent?: { scope?: string } }>).map((e) => [e.ver, e.consent?.scope]);
      expect(await repo.clearArchivedConsents(ref), 'nothing archived').to.deep.equal([]);
      // Two versions shared, by two people, and the third, the one there now, shared too.
      const vers: string[] = [];
      for (const [by, scope, next] of [[dana, 'everyone', 'Two.'], [bob, 'people', 'Three.']] as const) {
        const ver = String((await repo.findMessage(s._id, org, a._id))!.labelVer);
        vers.push(ver);
        expect(
          await repo.setAnswerConsent(ref, {
            labelVer: ver, expected: null, consent: { by, at: new Date(), ver, scope },
            ...(scope === 'people' && { consentTo: [{ userId: bob, memberSince: 'direct:1' }] }), covers: scope === 'people' ? [bob] : 'everyone',
          }),
        ).to.deep.equal([]);
        await repo.replaceMessage(a._id, org, version(next));
      }
      const current = String((await repo.findMessage(s._id, org, a._id))!.labelVer);
      await repo.setAnswerConsent(ref, { labelVer: current, expected: null, consent: { by: dana, at: new Date(), ver: current, scope: 'everyone' }, covers: 'everyone' });
      expect(await history()).to.deep.equal([[vers[0], 'everyone'], [vers[1], 'people']]);
      expect(await repo.clearArchivedConsents(ref, { by: fx.newId() }), "somebody else's").to.deep.equal([]);
      expect(await repo.clearArchivedConsents(ref, { ver: current }), 'the current version is not archived').to.deep.equal([]);
      const one = await repo.clearArchivedConsents(ref, { ver: vers[0] });
      expect(one.map((c) => [c.by, c.ver, c.scope])).to.deep.equal([[dana, vers[0], 'everyone']]);
      expect(await history()).to.deep.equal([[vers[0], undefined], [vers[1], 'people']]);
      const rest = await repo.clearArchivedConsents(ref, { by: bob });
      expect(rest.map((c) => [c.by, c.ver, c.scope])).to.deep.equal([[bob, vers[1], 'people']]);
      expect(await history()).to.deep.equal([[vers[0], undefined], [vers[1], undefined]]);
      expect(await repo.clearArchivedConsents(ref), 'nothing left').to.deep.equal([]);
      expect(await shareOf(org, a._id), 'the current version').to.deep.equal({ by: dana, scope: 'everyone', people: [] });
      expect(await repo.clearArchivedConsents({ ...ref, orgId: fx.newId() }), 'another org').to.deep.equal([]);
    });

    it('a share is written only over the share it was read with, and answers the open asks it covers', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId(), carol = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      // No ask yet: a first share creates nothing to answer.
      const toBob = { by: dana, at: new Date(), ver: v, scope: 'people' as const };
      const bobOnly = [{ userId: bob, memberSince: `direct:${bob}` }];
      expect(await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent: toBob, consentTo: bobOnly, covers: [bob] })).to.deep.equal([]);
      expect(await shareOf(org, ref.messageId)).to.deep.equal({ by: dana, scope: 'people', people: [bob] });
      // Read before that share: refused, and nothing changes.
      const stale = { by: dana, at: new Date(), ver: v, scope: 'everyone' as const };
      expect(await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent: stale, covers: 'everyone' })).to.equal(null);
      expect(await repo.setAnswerConsent(ref, { labelVer: 'another-version', expected: toBob, consent: stale, covers: 'everyone' })).to.equal(null);
      expect(await shareOf(org, ref.messageId)).to.deep.equal({ by: dana, scope: 'people', people: [bob] });
      // Over the share it read: written, its people replaced by everyone, and the open asks of its version answered.
      await repo.addShareRequest(ref, ver, ask(carol, v), toBob);
      const everyone = { by: dana, at: new Date(), ver: v, scope: 'everyone' as const };
      expect(await repo.setAnswerConsent(ref, { labelVer: ver, expected: toBob, consent: everyone, covers: 'everyone' })).to.deep.equal([carol]);
      expect(await shareOf(org, ref.messageId)).to.deep.equal({ by: dana, scope: 'everyone', people: [] });
      expect(await repo.closeShareRequests(ref, { ver: v, state: 'dismissed' }), 'no ask is left open').to.deep.equal([]);
    });

    it('a share with people names again nobody whose share was stopped since it was read', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId(), carol = fx.newId(), zed = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      const entry = (userId: string) => ({ userId, memberSince: `direct:${userId}` });
      const toBob = { by: dana, at: new Date(), ver: v, scope: 'people' as const };
      await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent: toBob, consentTo: [entry(bob)], covers: [bob] });
      // Carol added: the share as read names Bob, who is still named.
      const andCarol = { by: dana, at: new Date(toBob.at.getTime() + 1), ver: v, scope: 'people' as const };
      await repo.setAnswerConsent(ref, { labelVer: ver, expected: toBob, consent: andCarol, consentTo: [entry(bob), entry(carol)], covers: [carol] });
      expect(await shareOf(org, ref.messageId)).to.deep.equal({ by: dana, scope: 'people', people: [bob, carol] });
      // Zed added from that same read, after Bob's share was stopped: nothing is written.
      expect(await repo.changeAnswerConsent(ref, { labelVer: ver, expected: andCarol, stop: true, people: [bob] })).to.equal(true);
      const andZed = { by: dana, at: new Date(andCarol.at.getTime() + 1), ver: v, scope: 'people' as const };
      const stale = { labelVer: ver, expected: andCarol, consent: andZed, consentTo: [entry(bob), entry(carol), entry(zed)], covers: [zed] };
      expect(await repo.setAnswerConsent(ref, stale), 'read before the stop').to.equal(null);
      expect(await shareOf(org, ref.messageId)).to.deep.equal({ by: dana, scope: 'people', people: [carol] });
      // Read again, as a writer does on a miss.
      expect(await repo.setAnswerConsent(ref, { ...stale, consentTo: [entry(carol), entry(zed)] })).to.deep.equal([]);
      expect(await shareOf(org, ref.messageId)).to.deep.equal({ by: dana, scope: 'people', people: [carol, zed] });
    });

    it('ending a share answers the share it ended and whom it covered, once', async () => {
      const org = fx.newId(), dana = fx.newId(), bob = fx.newId();
      const { ref, ver } = await answerOf(org, dana);
      const v = ver ?? 'legacy';
      const at = new Date();
      const toBob = { by: dana, at, ver: v, scope: 'people' as const };
      await repo.setAnswerConsent(ref, { labelVer: ver, expected: null, consent: toBob, consentTo: [{ userId: bob, memberSince: 'direct:1' }], covers: [bob] });
      expect(await repo.clearAnswerConsent(ref, fx.newId()), 'only the one who made it may end it this way').to.equal(null);
      const ended = await repo.clearAnswerConsent(ref);
      expect(ended).to.deep.equal({ consent: { by: dana, at, ver: v, scope: 'people' }, consentTo: [{ userId: bob, memberSince: 'direct:1' }] });
      expect(await shareOf(org, ref.messageId)).to.equal(null);
      expect(await repo.clearAnswerConsent(ref), 'nothing left to end').to.equal(null);
    });
  });

  describe('answer labels', () => {
    // An answer that read record R; the strings are unique so any copy of them in a returned row is found.
    const LABEL = {
      v: 5,
      ver: '',
      contentHash: '',
      direct: { records: ['rec-CANARY-R'], vrids: ['vrid-CANARY-R'], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
      parents: [],
      complete: true,
      tagset: 1,
      pub: false,
    };
    const labelled = (content: string): NewMessage =>
      botMsg(content, { provenance: LABEL as never, parts: [{ type: 'text', content }] as never });
    const carriesNoLabel = (row: object | null | undefined): void => {
      expect(row).to.be.an('object');
      expect(row).to.not.have.any.keys('provenance', 'labelHistory');
      expect(JSON.stringify(row)).to.not.include('CANARY');
    };
    /** The rows a write returned, each one there. */
    const written = <T>(rows: T[], n: number): T[] => {
      expect(rows).to.have.length(n);
      return rows;
    };

    it('an answer is stored with a version id, and no write or read returns its label', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [a] = written(await repo.appendMessages(s._id, org, [labelled('Revenue grew.')]), 1) as [MessageDto];
      expect(a.labelVer).to.match(HEX);
      carriesNoLabel(a);
      carriesNoLabel(await repo.findMessage(s._id, org, a._id));
      for (const row of await repo.listMessages(s._id, { orgId: org })) carriesNoLabel(row.dto);
      for (const rows of (await repo.listMessagesOfSessions([s._id], { orgId: org })).values()) {
        for (const row of rows) carriesNoLabel(row.dto);
      }
    });

    it('a replaced answer gets a new version id and its write returns no label', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [a] = written(await repo.appendMessages(s._id, org, [labelled('One.')]), 1) as [MessageDto];
      const replaced = await repo.replaceMessage(a._id, org, labelled('Two.'));
      expect(replaced!.labelVer).to.match(HEX);
      expect(replaced!.labelVer).to.not.equal(a.labelVer);
      carriesNoLabel(replaced!);
      expect((await repo.findMessage(s._id, org, a._id))!.labelVer).to.equal(replaced!.labelVer);
    });

    it('a regenerated, edited or removed answer saved without a lease archives the run its steps name', async () => {
      const org = fx.newId(), user = fx.newId();
      // No `runId` on the row: the run that wrote it is named only by its steps.
      const leaseless = (content: string, run: string): NewMessage =>
        botMsg(content, {
          provenance: LABEL as never,
          parts: [{ type: 'text', content }, { type: 'tool', toolName: 'artifacts.save_artifact', runId: run }] as never,
        });
      const s = await open(org, user);
      const [q, a] = written(await repo.appendMessages(s._id, org, [userMsg('Write the notes.'), leaseless('One.', 'run-a')]), 2) as [MessageDto, MessageDto];
      const archived = async () =>
        ((((await repo.listMessageLabels(org, [a._id])).get(a._id)?.labelHistory ?? []) as Array<{ runId?: string; retiredAt?: unknown }>)).map(
          (e) => [e.runId ?? null, e.retiredAt !== undefined],
        );
      const ofRun = async (run: string) => (await repo.listMessagesOfRuns(org, [s._id], [run])).map((r) => r._id);

      expect(await repo.replaceMessage(a._id, org, leaseless('Two.', 'run-b')), 'regenerated').to.not.equal(null);
      expect(await archived()).to.deep.equal([['run-a', false]]);

      expect(await repo.updateUserQueryContent(q._id, org, s._id, 'Write the notes again.')).to.not.equal(null);
      expect(await repo.replaceMessage(a._id, org, leaseless('Three.', 'run-c')), 'answered again after the edit').to.not.equal(null);
      expect(await archived()).to.deep.equal([['run-a', false], ['run-b', false]]);

      expect(await repo.retireMessages(s._id, org, [a._id], user), 'removed').to.equal(1);
      expect(await archived()).to.deep.equal([['run-a', false], ['run-b', false], ['run-c', true]]);
      for (const run of ['run-a', 'run-b', 'run-c']) expect(await ofRun(run), run).to.deep.equal([a._id]);
    });

    it('listMessageLabels reads what the reader check reads: the label, the text and steps it is hashed over, what its run read, and nothing of the citations, tool output or files', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [cit] = await repo.createCitations([{ content: 'c', chunkIndex: 1, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId: 'rec', recordName: 'n', origin: 'o' } }]);
      const [a] = written(
        await repo.appendMessages(s._id, org, [
          {
            ...labelled('Revenue grew.'),
            citations: [{ citationId: cit!._id, relevanceScore: 0.5 }],
            referenceData: [{ name: 'PROJ-1', id: '1', type: 'issue', app: 'jira' }],
            followUpQuestions: [{ question: 'And Q4?', confidence: 'High' }],
            reasoning: [{ content: 'read R first' }],
            tools: [{ toolName: 'jira__search_issues', toolResult: { rows: 3 } }],
            sourcesRead: { recordIds: ['rec'], complete: false, callsCounted: true },
          } as NewMessage,
        ]),
        1,
      ) as [MessageDto];
      const row = (await repo.listMessageLabels(org, [a._id])).get(a._id);
      expect(row!.sourcesRead).to.deep.equal({ recordIds: ['rec'], complete: false, callsCounted: true });
      expect(row).to.be.an('object');
      expect(row).to.include({ _id: a._id, sessionId: s._id, seq: a.seq, messageType: 'bot_response', content: 'Revenue grew.', labelVer: a.labelVer });
      expect(row!.parts).to.deep.equal([{ type: 'text', content: 'Revenue grew.' }]);
      expect((row!.provenance as { ver?: string }).ver).to.equal(a.labelVer);
      expect(row).to.not.have.any.keys('citations', 'referenceData', 'followUpQuestions', 'reasoning', 'tools', 'attachments', 'feedback', 'modelInfo');
      expect(row).to.not.have.property('copied');
      expect(await repo.listMessageLabels(fx.newId(), [a._id])).to.have.property('size', 0);
    });

    it('listMessageLabels reads a card reply\'s option ids and whether it was typed while its card was open, and a plain question has neither', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const answers = [{ questionUuid: 'q-1', optionIds: ['o-2'] }];
      const [picked, typed, plain] = written(
        await repo.appendMessages(s._id, org, [
          { messageType: 'user_query', content: 'Option 2', answers } as NewMessage,
          { messageType: 'user_query', content: 'Europe', openCardReply: true } as NewMessage,
          { messageType: 'user_query', content: 'And the budget?' } as NewMessage,
        ]),
        3,
      ) as [MessageDto, MessageDto, MessageDto];
      const rows = await repo.listMessageLabels(org, [picked._id, typed._id, plain._id]);
      expect(rows.get(picked._id)!.answers).to.deep.equal(answers);
      expect(rows.get(typed._id)!.openCardReply).to.equal(true);
      expect(rows.get(plain._id)).to.not.have.any.keys('answers', 'openCardReply');
    });

    it('listMessageLabels says of a row that it is a copy, and what its run read and was given', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const read = { recordIds: ['rec-1'], complete: true, asAgent: true };
      const given = { recordIds: ['rec-2'], complete: true };
      const [a] = written(
        await repo.appendMessages(s._id, org, [{ ...labelled('Revenue grew.'), copied: true, sourcesRead: read, sourcesGiven: given } as NewMessage]),
        1,
      ) as [MessageDto];
      expect((await repo.listMessageLabels(org, [a._id])).get(a._id)).to.deep.include({ copied: true, sourcesRead: read, sourcesGiven: given });
    });

    it('a reference a copy could not open is stored as one', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const reference = { name: 'Restricted source', redacted: true };
      await repo.appendMessages(s._id, org, [{ ...userMsg('q'), referenceData: [reference] } as NewMessage]);
      const row = (await repo.listMessages(s._id, { orgId: org })).at(-1)!.dto;
      expect(row.referenceData).to.deep.equal([reference]);
    });

    it('listMessagesOfRuns finds nothing for a run no message of the chats carries, and reads only the org asked for', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      written(await repo.appendMessages(s._id, org, [labelled('Revenue grew.')]), 1);
      expect(await repo.listMessagesOfRuns(org, [s._id], ['run-nobody-wrote'])).to.deep.equal([]);
      expect(await repo.listMessagesOfRuns(fx.newId(), [s._id], ['run-nobody-wrote'])).to.deep.equal([]);
      expect(await repo.listMessagesOfRuns(org, [], ['run-nobody-wrote'])).to.deep.equal([]);
      expect(await repo.listMessagesOfRuns(org, [s._id], [])).to.deep.equal([]);
    });

    it('listStepsOfRuns reads the steps of the answers these runs wrote in one chat, removed ones too, and nothing else of them', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user), other = await open(org, user);
      const deep = { type: 'tool_call', toolName: 'c', status: 'completed', args: 'kept below two levels' };
      const answer = (runId: string, parts: unknown[], over: object = {}) =>
        ({ messageType: 'bot_response', content: 'SECRET-TEXT', runId, parts, ...over }) as unknown as NewMessage;
      const parts = [
        { type: 'text', content: 'SECRET-TEXT' },
        { type: 'tool_call', toolCallId: 'x', toolName: 'jira__search', status: 'failed', args: 'SECRET-ARGS', resultPreview: 'SECRET-RESULT' },
        { type: 'sub_agent', parts: [{ type: 'tool_call', toolName: 'b', status: 'completed', args: 'SECRET-ARGS', parts: [deep] }] },
      ];
      const sourcesRead = { recordIds: ['r'], complete: true, callsCounted: true };
      const [a, gone] = written(
        await repo.appendMessages(s._id, org, [answer('run-1', parts, { sourcesRead }), answer('run-2', parts), answer('run-3', [])]),
        3,
      );
      await repo.appendMessages(other._id, org, [answer('run-1', [])]);
      expect(await repo.retireMessages(s._id, org, [gone!._id], user)).to.equal(1);
      expect(a).to.not.equal(undefined);
      const read = (await repo.listStepsOfRuns(org, s._id, ['run-1', 'run-2'])).sort((x, y) => x.runId.localeCompare(y.runId));
      expect(read.map((r) => [r.runId, r.removed])).to.deep.equal([['run-1', false], ['run-2', true]]);
      expect(read[0]).to.deep.equal({
        runId: 'run-1',
        removed: false,
        parts: [
          { type: 'text' },
          { type: 'tool_call', toolName: 'jira__search', status: 'failed' },
          { type: 'sub_agent', parts: [{ type: 'tool_call', toolName: 'b', status: 'completed', parts: [deep] }] },
        ],
        sourcesRead,
      });
      expect(JSON.stringify(read)).to.not.contain('SECRET');
      expect(await repo.listStepsOfRuns(fx.newId(), s._id, ['run-1']), 'another org').to.deep.equal([]);
      expect(await repo.listStepsOfRuns(org, s._id, []), 'no run').to.deep.equal([]);
    });

    it('listLabelledAnswers reads the labels answers keep, with the lists beside them and their versions, of one chat up to a place in it', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user), other = await open(org, user);
      const label = { complete: true, sources: [{ kind: 'indexed', recordId: 'rec-1' }] };
      const lists = { sourcesRead: { recordIds: ['rec-2'], complete: true }, sourcesGiven: { recordIds: [], complete: true, read: ['rec-3'] } };
      const answer = (over: object) => ({ messageType: 'bot_response', content: 'SECRET-TEXT', ...over }) as unknown as NewMessage;
      const rows = written(
        await repo.appendMessages(s._id, org, [
          userMsg('q'), answer({ label }), answer({ label: { complete: true, sources: [] } }), answer(lists),
          answer({ label, ...lists }), answer({ label, messageType: 'error' }), answer({ label }),
        ]),
        7,
      );
      await repo.appendMessages(other._id, org, [answer({ label })]);
      const [first, both, failed] = [rows[1]!.seq, rows[4]!.seq, rows[5]!.seq];
      const at = (i: number) => {
        const { seq, labelVer } = rows[i]!;
        expect(labelVer).to.be.a('string');
        return { seq, labelVer };
      };
      const read = await repo.listLabelledAnswers(org, s._id, failed);
      expect(read).to.deep.equal([
        { ...at(1), label }, { ...at(2), label: { complete: true, sources: [] } }, at(3), { ...at(4), label, ...lists }, { ...at(5), label },
      ]);
      // Written again, it comes with its new version and what is kept with that.
      const remade = await repo.replaceMessage(rows[4]!._id, org, answer({}));
      expect(remade?.labelVer).to.be.a('string').and.not.equal(rows[4]!.labelVer);
      expect((await repo.listLabelledAnswers(org, s._id, both)).at(-1)).to.deep.equal({ seq: both, labelVer: remade!.labelVer });
      expect(await repo.listLabelledAnswers(org, s._id, first), 'up to a place').to.have.length(1);
      expect(await repo.listLabelledAnswers(fx.newId(), s._id, failed), 'another org').to.deep.equal([]);
      expect(await repo.listLabelledAnswers(org, 'no-id', failed), 'no chat').to.deep.equal([]);
      // An answer removed since may have been given to a later one: its label stays.
      expect(await repo.retireMessages(s._id, org, [rows[1]!._id], user)).to.equal(1);
      expect((await repo.listLabelledAnswers(org, s._id, first)).map((row) => row.label), 'removed').to.deep.equal([label]);
    });

    it("the reader check's kept closures: nothing for a key never kept, nothing of another org, nothing for an empty list", async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const key = `${fx.newId()}@${fx.newId()}`;
      expect((await repo.listAnswerClosures(org, [key])).size).to.equal(0);
      expect((await repo.listAnswerClosures(org, [])).size).to.equal(0);
      await repo.saveAnswerClosures(org, []);
      expect((await repo.listAnswerClosures(fx.newId(), [key])).size).to.equal(0);
      expect(await repo.listShareMarks(org, [s._id])).to.deep.equal([]);
      expect(await repo.listShareMarks(org, [])).to.deep.equal([]);
    });

    it('a kept closure is read back whole by its key, replaced under the same key, kept to its org, and goes with its chat', async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const s = await open(org, user);
      const rowId = fx.newId(), ver = fx.newId();
      const doc = (digest: string) => ({
        _id: `${rowId}@${ver}`, orgId: org, sessionId: s._id, rowId, ver, rev: 1,
        self: { askers: {}, rows: ['r'] }, add: {}, chain: [{ key: 'k@v', digest: 'd' }], folded: [], size: 3, spans: ['x'],
        pub: { self: false, below: false, rows: [], chats: [] }, shares: { [s._id]: [] }, digest, at: new Date(1_700_000_000_000),
      });
      await repo.saveAnswerClosures(org, [doc('one')]);
      expect((await repo.listAnswerClosures(org, [doc('one')._id, 'nothing@here'])).get(doc('one')._id)).to.deep.equal(doc('one'));
      await repo.saveAnswerClosures(org, [doc('two')]);
      expect((await repo.listAnswerClosures(org, [doc('two')._id])).get(doc('two')._id)?.digest).to.equal('two');
      // a batch that names one key twice keeps one closure under it (the other entries of the batch are written too)
      const otherKey = { ...doc('three'), _id: `${fx.newId()}@${ver}` };
      await repo.saveAnswerClosures(org, [doc('three'), otherKey, doc('four')]);
      const twice = await repo.listAnswerClosures(org, [doc('four')._id, otherKey._id]);
      expect(twice.size).to.equal(2);
      expect(['three', 'four']).to.include(twice.get(doc('four')._id)?.digest);
      await repo.saveAnswerClosures(org, [doc('two')]);
      expect((await repo.listAnswerClosures(other, [doc('two')._id])).size, 'another org').to.equal(0);
      await repo.saveAnswerClosures(other, [doc('theirs')]);
      expect((await repo.listAnswerClosures(org, [doc('two')._id])).get(doc('two')._id)?.digest, 'a closure of another org is not written').to.equal('two');
      await repo.discardSession(s._id, org);
      expect((await repo.listAnswerClosures(org, [doc('two')._id])).size, 'gone with its chat').to.equal(0);
    });

    it('a question gets no version id: only answers and errors carry a label', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [question, failure] = written(
        await repo.appendMessages(s._id, org, [
          userMsg('What changed?'),
          { messageType: 'error', content: 'Failed.', createdAt: new Date(), updatedAt: new Date() },
        ]),
        2,
      ) as [MessageDto, MessageDto];
      expect(question.labelVer).to.equal(undefined);
      expect(failure.labelVer).to.match(HEX);
    });
  });

  describe('turn writes: change stamps, removal, authorship', () => {
    const stampsOf = async (org: string, sessionId: string): Promise<Array<number | undefined>> =>
      (await repo.listMessages(sessionId, { orgId: org })).map((r) => r.dto.changeRev);

    it('appendMessages takes one change stamp per row from the session and keeps who asked', async () => {
      const org = fx.newId(), user = fx.newId(), asker = fx.newId();
      const s = await open(org, user);
      const [q] = await repo.appendMessages(s._id, org, [{ ...userMsg('q2'), authorUserId: asker }]);
      const [a] = await repo.appendMessages(s._id, org, [botMsg('a2', { requestedBy: asker, inReplyTo: q!._id })]);
      expect(q).to.include({ authorUserId: asker });
      expect(a).to.include({ requestedBy: asker, inReplyTo: q!._id });
      const stamps = await stampsOf(org, s._id);
      expect(stamps).to.have.length(3);
      expect(stamps[1]).to.equal((stamps[0] as number) + 1);
      expect(stamps[2]).to.equal((stamps[1] as number) + 1);
      const first = await repo.reserveChangeRevs(s._id, org, 2);
      expect(first).to.equal((stamps[2] as number) + 1);
      expect(await repo.reserveChangeRevs(s._id, org, 1)).to.equal(first + 2);
    });

    it('a row changed in place takes a newer stamp and keeps its place', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [a] = await repo.appendMessages(s._id, org, [botMsg('old')]);
      const replaced = await repo.replaceMessage(a!._id, org, botMsg('new'));
      expect(replaced).to.include({ _id: a!._id, seq: a!.seq, content: 'new' });
      expect(replaced!.changeRev).to.be.greaterThan(a!.changeRev as number);
      const q = (await repo.listMessages(s._id, { orgId: org, limit: 1 }))[0]!.dto;
      const edited = await repo.updateUserQueryContent(q._id, org, s._id, 'edited');
      expect(edited).to.include({ content: 'edited', seq: q.seq });
      expect(edited!.changeRev).to.be.greaterThan(replaced!.changeRev as number);
    });

    it('appendMessages moves the session\'s activity, unless told to keep it', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { lastActivityAt: 99 });
      await repo.appendMessages(s._id, org, [botMsg('kept')], undefined, { keepActivity: true });
      expect((await repo.findById(s._id))!.lastActivityAt).to.equal(99);
      await repo.appendMessages(s._id, org, [botMsg('moved')]);
      expect((await repo.findById(s._id))!.lastActivityAt).to.be.greaterThan(99);
    });

    it('setArchived changes a chat only from the other state, so of two concurrent requests the second changes nothing', async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const s = await open(org, user);
      expect(await repo.setArchived(CHAT, s._id, org, { by: user })).to.not.equal(null);
      expect(await repo.setArchived(CHAT, s._id, org, { by: other })).to.equal(null);
      expect((await repo.findById(s._id))!.archivedBy).to.equal(user);
      expect(await repo.setArchived(CHAT, s._id, org, null)).to.not.equal(null);
      expect(await repo.setArchived(CHAT, s._id, org, null)).to.equal(null);
    });

    it('replaceMessage never writes over a retired row', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [a] = await repo.appendMessages(s._id, org, [botMsg('a')]);
      expect(await repo.retireMessages(s._id, org, [a!._id], user)).to.equal(1);
      expect(await repo.replaceMessage(a!._id, org, botMsg('regenerated'))).to.equal(null);
      expect(await repo.findMessage(s._id, org, a!._id)).to.equal(null);
      expect((await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto.content)).to.deep.equal(['hi']);
    });

    it('retireMessages keeps an emptied marker that no read shows, counts or edits', async () => {
      const org = fx.newId(), user = fx.newId(), by = fx.newId();
      const s = await open(org, user);
      const [a, b] = await repo.appendMessages(s._id, org, [botMsg('a'), userMsg('b')]);
      expect(await repo.retireMessages(s._id, fx.newId(), [a!._id], by)).to.equal(0);
      expect(await repo.retireMessages(fx.newId(), org, [a!._id], by)).to.equal(0);
      expect(await repo.retireMessages(s._id, org, [a!._id, b!._id, 'bad'], by)).to.equal(2);
      expect(await repo.retireMessages(s._id, org, [a!._id], by)).to.equal(0);
      expect((await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto.content)).to.deep.equal(['hi']);
      expect(await repo.countMessages(s._id, org)).to.equal(1);
      expect(await repo.findMessage(s._id, org, a!._id)).to.equal(null);
      expect(await repo.updateUserQueryContent(b!._id, org, s._id, 'again')).to.equal(null);
      expect(await repo.appendFeedback(a!._id, org, { isHelpful: true, feedbackProvider: user, timestamp: 1 })).to.equal(null);
      expect((await repo.listMessagesOfSessions([s._id], { orgId: org })).get(s._id)).to.have.length(1);
    });

    it('markAnswerActed stays on the answer, in its own organization only, beside what its metadata held', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [a, b] = await repo.appendMessages(s._id, org, [botMsg('a', { metadata: { modelVersion: 'v1' } } as never), botMsg('b')]);
      const metadataOf = async (id: string) => (await repo.findMessage(s._id, org, id))?.metadata as Record<string, unknown> | undefined;
      await repo.markAnswerActed(a!._id, fx.newId());
      expect((await metadataOf(a!._id))?.ranAction).to.equal(undefined);
      await repo.markAnswerActed(a!._id, org);
      await repo.markAnswerActed(b!._id, org);
      expect(await metadataOf(a!._id)).to.deep.include({ modelVersion: 'v1', ranAction: 'yes' });
      expect(await metadataOf(b!._id)).to.deep.include({ ranAction: 'yes' });
    });

    it('appendFeedback replaces the entry the same person gave before', async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const s = await open(org, user);
      const [a] = await repo.appendMessages(s._id, org, [botMsg('a')]);
      await repo.appendFeedback(a!._id, org, { isHelpful: true, feedbackProvider: user, timestamp: 1 });
      await repo.appendFeedback(a!._id, org, { isHelpful: true, feedbackProvider: other, timestamp: 2 });
      const fb = await repo.appendFeedback(a!._id, org, { isHelpful: false, feedbackProvider: user, timestamp: 3 });
      expect(fb!.feedback!.map((f) => [String(f.feedbackProvider), f.isHelpful])).to.deep.equal([
        [other, true],
        [user, false],
      ]);
    });

    it('patchTurnSession writes only what it names, keeps the newest errors and never a deleted chat', async () => {
      const org = fx.newId(), user = fx.newId(), asker = fx.newId();
      const s = await open(org, user, { title: 't' });
      expect(
        await repo.patchTurnSession(s._id, org, {
          lastActivityAt: 1234,
          status: 'Failed',
          failReason: 'why',
          failedRunBy: asker,
          modelInfo: { modelKey: 'k2', modelName: undefined },
          appendError: { message: 'e1', errorType: 't', requestedBy: asker },
        }),
      ).to.equal(true);
      let row = (await repo.findById(s._id))!;
      expect(row).to.include({ title: 't', status: 'Failed', failReason: 'why', lastActivityAt: 1234 });
      expect(row.modelInfo).to.include({ modelKey: 'k2' });
      expect(row.conversationErrors!.map((e) => e.message)).to.deep.equal(['e1']);
      // Every stored error entry carries its own id, on both stores.
      expect(String((row.conversationErrors![0] as { _id?: unknown })._id)).to.match(/^[0-9a-f]{24}$/);
      for (let i = 0; i < MAX_CONVERSATION_ERRORS; i += 1) {
        await repo.patchTurnSession(s._id, org, { lastActivityAt: 1, appendError: { message: `n${String(i)}` } });
      }
      await repo.patchTurnSession(s._id, org, { lastActivityAt: 2, clearFailReason: true, title: 't2' });
      row = (await repo.findById(s._id))!;
      expect(row.conversationErrors).to.have.length(MAX_CONVERSATION_ERRORS);
      expect(row.conversationErrors![0]!.message).to.equal('n0');
      expect(row.conversationErrors![MAX_CONVERSATION_ERRORS - 1]!.message).to.equal(`n${String(MAX_CONVERSATION_ERRORS - 1)}`);
      expect(row.failReason).to.equal(undefined);
      expect(row.title).to.equal('t2');
      expect(await repo.patchTurnSession(s._id, fx.newId(), { lastActivityAt: 3 })).to.equal(false);
      expect(await repo.patchTurnSession(fx.newId(), org, { lastActivityAt: 3 })).to.equal(false);
      // A run that holds no lease on the chat writes nothing.
      const fenced = await repo.patchTurnSession(s._id, org, { lastActivityAt: 4, leaseRunId: 'not-held', title: 'fenced' });
      expect(fenced).to.equal(false);
      expect((await repo.findById(s._id))!.title).to.equal('t2');
      await repo.softDelete(s._id, actor(org, user));
      expect(await repo.patchTurnSession(s._id, org, { lastActivityAt: 5 })).to.equal(false);
    });

    it('findLive: a live session of the org and kind, whoever owns it', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const a = await open(org, user, { sessionType: 'agent', agentKey: 'k' });
      expect((await repo.findLive(CHAT, s._id, org))!._id).to.equal(s._id);
      expect(await repo.findLive(CHAT, s._id, fx.newId())).to.equal(null);
      expect(await repo.findLive(CHAT, a._id, org)).to.equal(null);
      expect((await repo.findLive(agent('k'), a._id, org))!._id).to.equal(a._id);
      expect(await repo.findLive(agent('other'), a._id, org)).to.equal(null);
      expect(await repo.findLive(CHAT, 'bad', org)).to.equal(null);
      await repo.softDelete(s._id, actor(org, user));
      expect(await repo.findLive(CHAT, s._id, org)).to.equal(null);
    });

    it('createCitations keeps an id the caller allocated', async () => {
      const org = fx.newId(), id = fx.newId();
      const meta = { orgId: org, recordId: 'r1', mimeType: 'm', recordName: 'n', origin: 'o' };
      const [c] = await repo.createCitations([{ id, content: 'c', chunkIndex: 0, citationType: 't', metadata: meta }]);
      expect(c!._id).to.equal(id);
      expect((await repo.getCitations([id], org)).map((x) => x._id)).to.deep.equal([id]);
    });

    it('createCitations stores many at once: in the order given, each with its own id and its text as it is', async () => {
      const org = fx.newId();
      const texts = ['a "quoted", {braced} \\ text', 'NULL', 'two\nlines\t', "it's 100 % ✓ 😀", '{"json": [1, null]}'];
      const given = texts.map((content, i) => ({
        ...(i % 2 ? { id: fx.newId() } : {}),
        content,
        chunkIndex: i,
        citationType: `t${i}`,
        metadata: { orgId: org, recordId: `r${i}`, mimeType: 'm', recordName: content, origin: 'o' },
      }));
      const made = await repo.createCitations(given);
      const stored = await repo.getCitations(made.map((c) => c._id), org);
      for (const [i, c] of given.entries()) {
        if (c.id) expect(made[i]!._id).to.equal(c.id);
        const row = stored.find((r) => r._id === made[i]!._id)!;
        for (const r of [made[i]!, row]) {
          expect([r.content, r.chunkIndex, r.citationType, r.metadata.recordId, r.metadata.recordName]).to.deep.equal([
            c.content, i, c.citationType, `r${i}`, c.metadata.recordName,
          ]);
        }
      }
      expect(await repo.createCitations([])).to.deep.equal([]);
    });

    it('createCitations refuses a citation without a record id, or with a named id that is not an id', async () => {
      const org = fx.newId();
      const meta = { orgId: org, mimeType: 'm', recordName: 'n', origin: 'o' };
      const refused = async (work: () => Promise<unknown>): Promise<boolean> => {
        try {
          await work();
          return false;
        } catch {
          return true;
        }
      };
      expect(await refused(() => repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: meta }])), 'no record id').to.equal(true);
      expect(
        await refused(() => repo.createCitations([{ id: 'not-an-id', content: 'c', chunkIndex: 0, citationType: 't', metadata: { ...meta, recordId: 'r1' } }])),
        'a named id that is not an id',
      ).to.equal(true);
    });

    it('createCitations keeps a live source\'s kind and id, an explicit null box, and drops unknown metadata', async () => {
      const org = fx.newId(), id = fx.newId();
      const meta = { orgId: org, recordId: 'r1', mimeType: 'm', recordName: 'n', origin: 'o', sourceKind: 'live', externalRecordId: 'file-1', bounding_box: null, virtualRecordId: 'vr' };
      await repo.createCitations([{ id, content: 'c', chunkIndex: 0, citationType: 't', metadata: meta }]);
      const [stored] = await repo.getCitations([id], org);
      expect(stored!.metadata).to.include({ sourceKind: 'live', externalRecordId: 'file-1', bounding_box: null });
      expect(stored!.metadata).to.not.have.property('virtualRecordId');
    });

    // CIT-01 (MEM-V2-CIT-1a): the verification fields are kept before any writer sets them, and change nothing else.
    const VERIFICATION_FIELDS = {
      sourceKind: 'indexed',
      externalRevisionId: 'etag-7',
      blockId: 'blk-1',
      span: { start: 4, end: 19 },
      quote: { exact: 'ships in May', prefix: 'The plan ', suffix: '.' },
      blockHash: 'sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=',
      quoteHash: 'sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=',
      recordHash: 'md5-1B2M2Y8AsgTpgAmY7PhCfg==',
      fetchedAt: '2026-12-15T10:00:00.000Z',
      indexedAt: '2026-12-14T09:30:00.000Z',
    };

    it('createCitations keeps every verification field as written, and a citation without them reads as before', async () => {
      const org = fx.newId(), withFields = fx.newId(), without = fx.newId();
      const meta = { orgId: org, recordId: 'r1', mimeType: 'text/plain', recordName: 'n', origin: 'chat' };
      await repo.createCitations([
        { id: withFields, content: 'c', chunkIndex: 0, citationType: 't', metadata: { ...meta, ...VERIFICATION_FIELDS } },
        { id: without, content: 'c', chunkIndex: 0, citationType: 't', metadata: meta },
      ]);
      const [a, b] = await repo.getCitations([withFields, without], org).then((rows) =>
        [withFields, without].map((id) => rows.find((r) => r._id === id)!),
      );
      for (const [k, v] of Object.entries(VERIFICATION_FIELDS)) expect(a!.metadata[k], k).to.deep.equal(v);
      // Each row's metadata `_id` is its own; the rest must match.
      const withoutId = (m: Record<string, unknown>) => Object.fromEntries(Object.entries(m).filter(([k]) => k !== '_id'));
      const restA = withoutId(a!.metadata), restB = withoutId(b!.metadata);
      const newKeys = Object.keys(VERIFICATION_FIELDS).filter((k) => k !== 'sourceKind');
      expect(restB, 'no new key appears on an older citation').to.not.have.any.keys(...newKeys, 'sourceKind');
      const sameRest = Object.fromEntries(Object.entries(restA).filter(([k]) => !(k in VERIFICATION_FIELDS)));
      expect(sameRest).to.deep.equal(restB);
    });

    it('createCitations stores a chat citation with its references and hashes and no text at all (R4-1)', async () => {
      const org = fx.newId(), chat = fx.newId(), textFree = fx.newId(), record = fx.newId();
      const meta = { orgId: org, recordId: 'r1', mimeType: 'text/plain', recordName: 'n', origin: 'chat' };
      const { quote, ...refs } = { ...VERIFICATION_FIELDS, sourceKind: 'chat' };
      await repo.createCitations([
        // A writer that sends the chat's text anyway: none of it is kept; ' Chat ' is the chat kind.
        { id: chat, content: 'SECRET A', chunkIndex: 0, citationType: 't', metadata: { ...meta, ...VERIFICATION_FIELDS, sourceKind: ' Chat ', blockText: 'SECRET A', webUrl: 'https://x.test/c#:~:text=SECRET%20A' } },
        // What CIT-1b writes: references and hashes, no name and no text.
        { id: textFree, content: '', chunkIndex: 1, citationType: 't', metadata: { ...meta, recordName: '', sourceKind: 'chat', blockId: 'pv-1', span: { start: 0, end: 7 }, quoteHash: VERIFICATION_FIELDS.quoteHash } },
        { id: record, content: 'kept', chunkIndex: 2, citationType: 't', metadata: { ...meta, ...VERIFICATION_FIELDS, blockText: 'kept' } },
      ]);
      const rows = await repo.getCitations([chat, textFree, record], org);
      const row = (id: string) => rows.find((r) => r._id === id)!;
      for (const id of [chat, textFree]) {
        expect(row(id).content, id).to.equal('');
        // CIT-08: nor a link whose text fragment spells the words.
        expect(row(id).metadata).to.not.have.any.keys('quote', 'blockText', 'recordName', 'webUrl');
        expect(row(id).metadata.sourceKind).to.equal('chat');
      }
      for (const [k, v] of Object.entries(refs)) expect(row(chat).metadata[k], k).to.deep.equal(v);
      expect(row(textFree).metadata).to.include({ blockId: 'pv-1' });
      expect(row(record).content).to.equal('kept');
      expect(row(record).metadata).to.deep.include({ quote, blockText: 'kept' });
    });

    it('createCitations drops a malformed verification field and keeps the citation and the well-formed fields', async () => {
      const org = fx.newId(), id = fx.newId();
      const meta = {
        orgId: org, recordId: 'r1', mimeType: 'm', recordName: 'n', origin: 'o',
        span: 'x', quote: 'q', blockHash: {}, quoteHash: 'deadbeef', fetchedAt: '15/12/2026', blockId: 'blk-1',
        indexedAt: VERIFICATION_FIELDS.indexedAt, recordHash: VERIFICATION_FIELDS.recordHash,
      };
      await repo.createCitations([{ id, content: 'c', chunkIndex: 0, citationType: 't', metadata: meta }]);
      const [stored] = await repo.getCitations([id], org);
      expect(stored!.content).to.equal('c');
      expect(stored!.metadata).to.not.have.any.keys('span', 'quote', 'blockHash', 'quoteHash', 'fetchedAt');
      expect(stored!.metadata).to.include({ blockId: 'blk-1', indexedAt: meta.indexedAt, recordHash: meta.recordHash });
    });

    it('createCitations keeps only the declared fields of a span and a quote', async () => {
      const org = fx.newId(), id = fx.newId();
      const meta = {
        orgId: org, recordId: 'r1', mimeType: 'm', recordName: 'n', origin: 'o',
        span: { start: 1, end: 2, unit: 'char' }, quote: { exact: 'x', hint: 'y' }, fetchedAt: VERIFICATION_FIELDS.fetchedAt,
      };
      await repo.createCitations([{ id, content: 'c', chunkIndex: 0, citationType: 't', metadata: meta }]);
      const [stored] = await repo.getCitations([id], org);
      expect(stored!.metadata.span).to.deep.equal({ start: 1, end: 2 });
      expect(stored!.metadata.quote).to.deep.equal({ exact: 'x' });
    });

    // CIT-09 (MEM-V2-CIT-5): the backfill of an older answer citation's block references.
    const legacyMeta = (org: string, over: Record<string, unknown> = {}) => ({
      orgId: org, recordId: 'r1', mimeType: 'text/plain', recordName: 'n', origin: 'o',
      blockNum: [3], blockType: 'text', blockText: 'The plan ships in May.', ...over,
    });
    const HASH = VERIFICATION_FIELDS.blockHash;

    it('citationsAfter pages one org\'s citations in id order after a cursor', async () => {
      const org = fx.newId(), other = fx.newId();
      const ids = [fx.newId(), fx.newId(), fx.newId()].sort();
      // Written in reverse, so the page's order is its own and not the order the store kept them in.
      for (const id of [...ids].reverse())
        await repo.createCitations([{ id, content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org) }]);
      await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(other) }]);
      const first = await repo.citationsAfter(org, { limit: 2 });
      expect(first.map((c) => c._id)).to.deep.equal(ids.slice(0, 2));
      expect(first[0]!.metadata).to.include({ blockText: 'The plan ships in May.', blockType: 'text' });
      expect(first[0]!.metadata.blockNum).to.deep.equal([3]);
      expect((await repo.citationsAfter(org, { after: ids[1], limit: 2 })).map((c) => c._id)).to.deep.equal([ids[2]]);
      expect(await repo.citationsAfter(org, { after: ids[2], limit: 2 })).to.deep.equal([]);
      expect(await repo.citationsAfter(org, { limit: 0 })).to.deep.equal([]);
    });

    it('fillCitationBlocks sets the block id and hash of a citation that has none, and nothing else', async () => {
      const org = fx.newId(), id = fx.newId(), noHash = fx.newId();
      await repo.createCitations([
        { id, content: 'chunk text', chunkIndex: 4, citationType: 't', metadata: legacyMeta(org) },
        { id: noHash, content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org) },
      ]);
      const [before] = await repo.getCitations([id], org);
      expect(await repo.fillCitationBlocks(org, [{ citationId: id, blockId: 'blk-3', blockHash: HASH }, { citationId: noHash, blockId: 'blk-9' }])).to.equal(2);
      const rows = await repo.getCitations([id, noHash], org);
      const after = rows.find((r) => r._id === id)!;
      expect(after.metadata).to.include({ blockId: 'blk-3', blockHash: HASH });
      const strip = (m: Record<string, unknown>) => Object.fromEntries(Object.entries(m).filter(([k]) => k !== 'blockId' && k !== 'blockHash'));
      expect(strip(after.metadata), 'no quote or span invented; the rest as it was').to.deep.equal(strip(before!.metadata));
      expect(after.metadata).to.not.have.any.keys('quote', 'span', 'quoteHash');
      expect([after.content, after.chunkIndex]).to.deep.equal(['chunk text', 4]);
      const bare = rows.find((r) => r._id === noHash)!;
      expect(bare.metadata.blockId).to.equal('blk-9');
      expect(bare.metadata).to.not.have.property('blockHash');
    });

    it('fillCitationBlocks never overwrites a block id, never writes another org\'s or a redacted citation, and a second run writes nothing', async () => {
      const org = fx.newId(), other = fx.newId();
      const has = fx.newId(), theirs = fx.newId(), redacted = fx.newId(), fresh = fx.newId();
      await repo.createCitations([
        { id: has, content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org, { blockId: 'emitted', blockHash: HASH }) },
        { id: redacted, content: '', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org, { blockText: undefined, recordDeleted: true }) },
        { id: fresh, content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org) },
      ]);
      await repo.createCitations([{ id: theirs, content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(other) }]);
      const fills = [has, theirs, redacted, fresh].map((citationId) => ({ citationId, blockId: 'filled' }));
      expect(await repo.fillCitationBlocks(org, fills)).to.equal(1);
      expect(await repo.fillCitationBlocks(org, fills), 'a second run').to.equal(0);
      const mine = await repo.getCitations([has, redacted, fresh], org);
      const by = (id: string) => mine.find((r) => r._id === id)!.metadata;
      expect(by(has)).to.include({ blockId: 'emitted' });
      expect(by(redacted)).to.not.have.property('blockId');
      expect(by(fresh)).to.include({ blockId: 'filled' });
      expect((await repo.getCitations([theirs], other))[0]!.metadata).to.not.have.property('blockId');
    });

    it('fillCitationBlocks refuses a malformed block id and drops a malformed hash, and a chat citation is never filled', async () => {
      const org = fx.newId(), a = fx.newId(), b = fx.newId(), chat = fx.newId();
      await repo.createCitations([
        { id: a, content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org) },
        { id: b, content: 'c', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org) },
        { id: chat, content: '', chunkIndex: 0, citationType: 't', metadata: legacyMeta(org, { sourceKind: 'chat', blockText: undefined, recordName: '' }) },
      ]);
      expect(await repo.fillCitationBlocks(org, [
        { citationId: a, blockId: '' },
        { citationId: b, blockId: 'blk-1', blockHash: 'deadbeef' },
        { citationId: chat, blockId: 'pv-1' },
        { citationId: 'not-an-id', blockId: 'blk-1' },
      ])).to.equal(1);
      const rows = await repo.getCitations([a, b, chat], org);
      const by = (id: string) => rows.find((r) => r._id === id)!.metadata;
      expect(by(a)).to.not.have.property('blockId');
      expect(by(b)).to.include({ blockId: 'blk-1' });
      expect(by(b)).to.not.have.property('blockHash');
      expect(by(chat)).to.not.have.property('blockId');
      expect(await repo.fillCitationBlocks(org, [])).to.equal(0);
    });
  });

  describe('conversation lists and per-conversation reads and writes', () => {
    const access = (over: Partial<ListAccess> = {}): ListAccess => ({ kind: 'chat', owned: true, shareRows: false, projectIds: [], ...over });
    const list = async (org: string, user: string, part: ConversationListPart, over: { skip?: number; limit?: number; countCap?: number } = {}) =>
      repo.listConversations({ ...part, orgId: org, userId: user, sort: { lastActivityAt: -1, _id: -1 }, skip: 0, limit: 50, countCap: 0, ...over });
    const titles = (rows: Array<{ title?: string }>) => rows.map((r) => r.title).sort();

    it('listConversations: a temporary chat is in no list, though its owner and its project would otherwise see it', async () => {
      const org = fx.newId(), user = fx.newId(), project = fx.newId();
      await open(org, user, { title: 'kept' });
      await open(org, user, { title: 'hidden', isTemporary: true, expiresAt: new Date(Date.now() + 60_000) });
      await open(org, user, { title: 'hidden in project', isTemporary: true, expiresAt: new Date(Date.now() + 60_000), projectId: project, projectVisibility: 'project' });
      const scope = { access: access({ kind: 'any', projectIds: [project] }) };
      const page = await list(org, user, { scope, archived: 'no' });
      expect(titles(page.rows)).to.deep.equal(['kept']);
    });

    it('listConversations: the default rule (own, share rows, project), the archive states and the request constraints', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), project = fx.newId();
      const t = Date.now();
      await open(org, owner, { title: 'own', lastActivityAt: t - 3 });
      const shared = await open(org, owner, { title: 'shared', lastActivityAt: t - 2 });
      await repo.setSharing(CHAT, shared._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      await open(org, owner, { title: 'in project', projectId: project, projectVisibility: 'project', lastActivityAt: t - 1 });
      await open(org, owner, { title: 'agent', sessionType: 'agent', agentKey: 'k' });
      const archived = await open(org, reader, { title: 'archived' });
      await repo.setArchived(CHAT, archived._id, org, { by: reader });

      expect(titles((await list(org, owner, { scope: { access: access() }, archived: 'no' })).rows)).to.deep.equal(['in project', 'own', 'shared']);
      const readerScope = { access: access({ owned: false, shareRows: true, projectIds: [project] }) };
      expect(titles((await list(org, reader, { scope: readerScope, archived: 'no' })).rows)).to.deep.equal(['in project', 'shared']);
      expect(titles((await list(org, reader, { scope: { access: access({ owned: false, shareRows: true }) }, archived: 'no' })).rows)).to.deep.equal(['shared']);
      expect(titles((await list(org, owner, { scope: { access: access({ kind: 'any' }) }, archived: 'no' })).rows)).to.deep.equal(['agent', 'in project', 'own', 'shared']);
      expect(titles((await list(org, owner, { scope: { access: access({ kind: 'any' }) }, archived: 'no', chatsOnly: true })).rows)).to.deep.equal(['in project', 'own', 'shared']);
      // Plain chats only, in a list of agent chats: nothing, and nothing counted.
      const noChats = await list(org, owner, { scope: { access: access({ kind: 'agent', agentKey: 'k' }) }, archived: 'no', chatsOnly: true }, { countCap: 10 });
      expect(noChats.rows).to.deep.equal([]);
      expect(noChats.total).to.equal(0);
      expect(titles((await list(org, owner, { scope: { access: access({ kind: 'agent', agentKey: 'k' }) }, archived: 'notTrue' })).rows)).to.deep.equal(['agent']);
      const ownArchivedAgent = await open(org, owner, { title: 'archived agent', sessionType: 'agent', agentKey: 'k' });
      await repo.setArchived(agent('k'), ownArchivedAgent._id, org, { by: owner });
      const agentsNotArchived = await list(org, owner, { scope: { access: access({ kind: 'agent', agentKey: 'k' }) }, archived: 'no' }, { countCap: 10 });
      expect(titles(agentsNotArchived.rows)).to.deep.equal(['agent']);
      expect(agentsNotArchived.total).to.equal(1);
      expect(titles((await list(org, reader, { scope: { access: access() }, archived: 'only' })).rows)).to.deep.equal(['archived']);
      expect((await list(org, reader, { scope: { access: access() }, archived: 'no' })).rows).to.deep.equal([]);
      expect(titles((await list(org, owner, { scope: { access: access() }, archived: 'no', projectFilter: { kind: 'unassigned' } })).rows)).to.deep.equal(['own', 'shared']);
      expect(titles((await list(org, owner, { scope: { access: access() }, archived: 'no', projectFilter: { kind: 'project', id: project } })).rows)).to.deep.equal(['in project']);
      expect(titles((await list(org, owner, { scope: { access: access() }, archived: 'no', isSharedFilter: true })).rows)).to.deep.equal(['shared']);
      expect(titles((await list(org, owner, { scope: { access: access() }, archived: 'no', id: shared._id })).rows)).to.deep.equal(['shared']);
      expect(titles((await list(org, owner, { scope: { access: access() }, archived: 'no', search: { escaped: 'proj', contentMatchIds: [shared._id] } })).rows)).to.deep.equal(['in project', 'shared']);
      // Newest first, one page, and the count capped.
      const page = await list(org, owner, { scope: { access: access() }, archived: 'no' }, { skip: 1, limit: 1, countCap: 2 });
      expect(titles(page.rows)).to.deep.equal(['shared']);
      expect(page.total).to.equal(2);
      expect((await list(org, owner, { scope: { access: access({ owned: false }) }, archived: 'no' }, { countCap: 10 })).total).to.equal(0);
      expect((await list(fx.newId(), owner, { scope: { access: access() }, archived: 'no' })).rows).to.deep.equal([]);
    });

    it('listConversations: each way keeps its own archive rule with `archived: any`, and a list of project chats only', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), project = fx.newId();
      const t = Date.now();
      const live = await open(org, owner, { title: 'project live', projectId: project, projectVisibility: 'project', lastActivityAt: t - 1 });
      const archivedProject = await open(org, owner, { title: 'project archived', projectId: project, projectVisibility: 'project' });
      await repo.setArchived(CHAT, archivedProject._id, org, { by: owner });
      const sharedChat = await open(org, owner, { title: 'shared chat archived' });
      await repo.setSharing(CHAT, sharedChat._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      await repo.setArchived(CHAT, sharedChat._id, org, { by: owner });
      const sharedAgent = await open(org, owner, { title: 'shared agent archived', sessionType: 'agent', agentKey: 'k' });
      await repo.setSharing(agent('k'), sharedAgent._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      await repo.setArchived(agent('k'), sharedAgent._id, org, { by: owner });
      // Archiving takes a chat from its project's members, and an agent chat from the people it was shared with.
      const reach = { access: access({ kind: 'any', owned: false, shareRows: true, projectIds: [project] }) };
      const all = await list(org, reader, { scope: reach, archived: 'any' }, { countCap: 10 });
      expect(titles(all.rows)).to.deep.equal(['project live', 'shared chat archived']);
      expect(all.total).to.equal(2);
      // The project's count is what its list shows.
      expect((await repo.countByProject(org, reader, [project], reach)).get(project)).to.equal(1);
      const projectOnly = { access: access({ kind: 'any', owned: false, shareRows: false, projectIds: [project] }) };
      expect(titles((await list(org, reader, { scope: projectOnly, archived: 'any' })).rows)).to.deep.equal(['project live']);
      const words = await repo.findContentCandidates({ orgId: org, userId: owner, parts: [{ scope: projectOnly, archived: 'any' }] }, 'hi', { sessions: 10, answers: 10, answersPerSession: 3 });
      expect(words.sessionIds).to.deep.equal([live._id]);
      // The owner still lists their own archived chats.
      expect(titles((await list(org, owner, { scope: { access: access({ kind: 'any' }) }, archived: 'only' })).rows)).to.deep.equal([
        'project archived',
        'shared agent archived',
        'shared chat archived',
      ]);
    });

    it('listConversations: the projects left out of a shared list take their chats with them, page and count, and no others', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), opens = fx.newId(), closed = fx.newId();
      for (const [title, projectId] of [['in no project', undefined], ['project they open', opens], ['project they cannot open', closed]] as const) {
        const chat = await open(org, owner, { title, ...(projectId && { projectId }) });
        await repo.setSharing(CHAT, chat._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      }
      const shared = async (over: Partial<ListAccess>) => {
        const page = await list(org, reader, { scope: { access: access({ kind: 'any', owned: false, shareRows: true, ...over }) }, archived: 'no' }, { countCap: 10 });
        expect(page.total).to.equal(page.rows.length);
        return titles(page.rows);
      };
      expect(await shared({ excludedProjectIds: [opens] })).to.deep.equal(['in no project', 'project they cannot open']);
      const everything = ['in no project', 'project they cannot open', 'project they open'];
      expect(await shared({ excludedProjectIds: [] })).to.deep.equal(everything);
      expect(await shared({})).to.deep.equal(everything);
    });

    it('listConversations: a list read by the project way only (neither own chats nor share rows), its page and its count', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), project = fx.newId();
      await open(org, owner, { title: 'in project', projectId: project, projectVisibility: 'project' });
      await open(org, owner, { title: 'own' });
      const projectOnly = { access: access({ kind: 'any', owned: false, shareRows: false, projectIds: [project] }) };
      const page = await list(org, reader, { scope: projectOnly, archived: 'no' }, { countCap: 10 });
      expect(titles(page.rows)).to.deep.equal(['in project']);
      expect(page.total).to.equal(1);
    });

    it('listConversations: a section of a project list for its caller, each paged and counted on its own', async () => {
      const org = fx.newId(), me = fx.newId(), other = fx.newId(), project = fx.newId();
      const t = Date.now();
      const inProject = { projectId: project };
      await open(org, me, { ...inProject, title: 'mine private', projectVisibility: 'private', lastActivityAt: t - 1 });
      await open(org, me, { ...inProject, title: 'mine no visibility', lastActivityAt: t - 2 });
      await open(org, me, { ...inProject, title: 'mine open to project', projectVisibility: 'project', lastActivityAt: t - 3 });
      const sharedByMe = await open(org, me, { ...inProject, title: 'mine shared', projectVisibility: 'private', lastActivityAt: t - 4 });
      await repo.setSharing(CHAT, sharedByMe._id, { isShared: true, sharedWith: [{ userId: other, accessLevel: 'read' }] });
      await open(org, other, { ...inProject, title: 'theirs open to project', projectVisibility: 'project', lastActivityAt: t - 5 });
      const sharedWithMe = await open(org, other, { ...inProject, title: 'theirs shared with me', projectVisibility: 'private', lastActivityAt: t - 6 });
      await repo.setSharing(CHAT, sharedWithMe._id, { isShared: true, sharedWith: [{ userId: me, accessLevel: 'read' }] });
      const sharedAndOpen = await open(org, other, { ...inProject, title: 'theirs shared and open', projectVisibility: 'project', lastActivityAt: t - 7 });
      await repo.setSharing(CHAT, sharedAndOpen._id, { isShared: true, sharedWith: [{ userId: me, accessLevel: 'read' }] });
      const openToAnother = await open(org, other, { ...inProject, title: 'theirs open, shared with another', projectVisibility: 'project', lastActivityAt: t - 8 });
      await repo.setSharing(CHAT, openToAnother._id, { isShared: true, sharedWith: [{ userId: fx.newId(), accessLevel: 'read' }] });
      await open(org, other, { ...inProject, title: 'theirs private', projectVisibility: 'private' });
      await open(org, me, { title: 'mine elsewhere' });
      const part: ConversationListPart = {
        scope: { access: access({ kind: 'any', shareRows: true, projectIds: [project] }) },
        archived: 'any',
        projectFilter: { kind: 'project', id: project },
      };
      // The whole list first, so each section is a part of what the caller sees there.
      const all = await list(org, me, part, { countCap: 10 });
      expect(titles(all.rows)).to.deep.equal(['mine no visibility', 'mine open to project', 'mine private', 'mine shared', 'theirs open to project', 'theirs open, shared with another', 'theirs shared and open', 'theirs shared with me']);
      const own = await list(org, me, { ...part, section: 'own' }, { countCap: 10 });
      expect(titles(own.rows)).to.deep.equal(['mine no visibility', 'mine private']);
      expect(own.total).to.equal(2);
      // Every chat someone else can read too: mine shared or open to the project, and whatever of theirs I may read.
      const readableByOthers = ['mine open to project', 'mine shared', 'theirs open to project', 'theirs open, shared with another', 'theirs shared and open', 'theirs shared with me'];
      const shared = await list(org, me, { ...part, section: 'shared' }, { countCap: 10 });
      expect(titles(shared.rows)).to.deep.equal(readableByOthers);
      expect(shared.total).to.equal(6);
      // Without share rows, what the project opens to me stays, whoever else it is shared with.
      const byProject = { ...part, scope: { access: access({ kind: 'any', shareRows: false, projectIds: [project] }) } };
      expect(titles((await list(org, me, { ...byProject, section: 'shared' })).rows)).to.deep.equal(readableByOthers.filter((title) => title !== 'theirs shared with me'));
      // Each section pages on its own, newest first, with the route's exact count (`countCap: 0`).
      const second = await list(org, me, { ...part, section: 'shared' }, { skip: 1, limit: 2, countCap: 0 });
      expect(second.rows.map((r) => r.title)).to.deep.equal(['mine shared', 'theirs open to project']);
      expect(second.total).to.equal(6);
      // The last person taken out of mine: it is mine alone again.
      await repo.setSharing(CHAT, sharedByMe._id, { isShared: false, sharedWith: [] });
      expect(titles((await list(org, me, { ...part, section: 'own' })).rows)).to.deep.equal(['mine no visibility', 'mine private', 'mine shared']);
      await repo.setSharing(CHAT, sharedByMe._id, { isShared: true, sharedWith: [{ userId: other, accessLevel: 'read' }] });
      // The other member's sections are theirs: my private chats are in neither.
      expect(titles((await list(org, other, { ...part, section: 'own' })).rows)).to.deep.equal(['theirs private']);
      expect(titles((await list(org, other, { ...part, section: 'shared' })).rows)).to.deep.equal(readableByOthers);
    });

    it('findContentCandidates: the caller\'s own words in their own chats of the list, and their answers for the reader check', async () => {
      const org = fx.newId(), owner = fx.newId(), other = fx.newId();
      const mine = await open(org, owner, {}, { ...userMsg('budget for q3'), authorUserId: owner });
      const answered = await open(org, owner, {}, userMsg('nothing here'));
      const [a] = await repo.appendMessages(answered._id, org, [botMsg('the budget is 12', { requestedBy: owner })]);
      await repo.appendMessages(answered._id, org, [{ messageType: 'tool_call', content: 'budget tool output', createdAt: new Date(), updatedAt: new Date() }]);
      await open(org, other, {}, userMsg('budget too'));
      const archivedChat = await open(org, owner, {}, userMsg('budget archived'));
      await repo.setArchived(CHAT, archivedChat._id, org, { by: owner });
      const part: ConversationListPart = { scope: { access: access({ kind: 'any', shareRows: true }) }, archived: 'no' };
      const found = await repo.findContentCandidates({ orgId: org, userId: owner, parts: [part] }, 'budget', { sessions: 10, answers: 10, answersPerSession: 3 });
      expect(found.sessionIds).to.deep.equal([mine._id]);
      expect(found.truncated).to.equal(false);
      expect(found.answers).to.deep.equal([{ _id: a!._id, sessionId: answered._id, seq: a!.seq }]);
      const capped = await repo.findContentCandidates({ orgId: org, userId: owner, parts: [{ ...part, archived: 'any' }] }, 'budget', { sessions: 1, answers: 10, answersPerSession: 3 });
      expect(capped.sessionIds).to.have.length(1);
      expect((await repo.findContentCandidates({ orgId: org, userId: owner, parts: [part] }, 'absent', { sessions: 10, answers: 10, answersPerSession: 3 })).sessionIds).to.deep.equal([]);
    });

    it('findContentCandidates: a participant\'s harness turn (named by senderId alone) is never the owner\'s words or answer (NB-16)', async () => {
      const org = fx.newId(), owner = fx.newId(), other = fx.newId();
      const chat = await open(org, owner, {}, { ...userMsg('nothing here'), authorUserId: owner });
      await repo.appendMessages(chat._id, org, [
        { ...userMsg('what is HERON-5151'), senderId: other },
        botMsg('the gate code is HERON-5151', { senderId: other }),
      ]);
      const part: ConversationListPart = { scope: { access: access({ kind: 'any' }) }, archived: 'no' };
      const found = await repo.findContentCandidates({ orgId: org, userId: owner, parts: [part] }, 'HERON-5151', { sessions: 10, answers: 10, answersPerSession: 3 });
      expect(found.sessionIds).to.deep.equal([]);
      expect(found.answers).to.deep.equal([]);
    });

    it('findContentCandidates says when its chat cap cut the search short, and ignores the part\'s own title search', async () => {
      const org = fx.newId(), owner = fx.newId();
      await open(org, owner, { title: 'Other' }, { ...userMsg('budget one'), authorUserId: owner });
      await open(org, owner, { title: 'Other too' }, { ...userMsg('budget two'), authorUserId: owner });
      const part: ConversationListPart = { scope: { access: access({ kind: 'any' }) }, archived: 'no', search: { escaped: 'budget', contentMatchIds: [] } };
      const capped = await repo.findContentCandidates({ orgId: org, userId: owner, parts: [part] }, 'budget', { sessions: 1, answers: 10, answersPerSession: 3 });
      expect(capped.sessionIds).to.have.length(1);
      expect(capped.truncated).to.equal(true);
      const all = await repo.findContentCandidates({ orgId: org, userId: owner, parts: [part] }, 'budget', { sessions: 10, answers: 10, answersPerSession: 3 });
      expect(all.sessionIds).to.have.length(2);
      expect(all.truncated).to.equal(false);
    });

    it('findContentCandidates gives the newest matching answers, at most so many of one chat', async () => {
      const org = fx.newId(), owner = fx.newId();
      const part: ConversationListPart = { scope: { access: access({ kind: 'any' }) }, archived: 'no' };
      const answersIn = async (n: number): Promise<string[]> => {
        const chat = await open(org, owner, {}, userMsg('nothing here'));
        const rows = await repo.appendMessages(chat._id, org, Array.from({ length: n }, (_, i) => botMsg(`budget ${i}`, { requestedBy: owner })));
        return rows.map((row) => row._id);
      };
      const older = await answersIn(1);
      const newer = await answersIn(4);
      const find = async (answers: number) =>
        (await repo.findContentCandidates({ orgId: org, userId: owner, parts: [part] }, 'budget', { sessions: 10, answers, answersPerSession: 3 })).answers.map((a) => a._id);
      expect(await find(10)).to.deep.equal([newer[3], newer[2], newer[1], older[0]]);
      expect(await find(2)).to.deep.equal([newer[3], newer[2]]);
    });

    it('findContentCandidates spends the answer cap only on chats their question did not match', async () => {
      const org = fx.newId(), owner = fx.newId();
      const answeredOnly = await open(org, owner, {}, userMsg('nothing here'));
      const [older] = await repo.appendMessages(answeredOnly._id, org, [botMsg('the budget is 12', { requestedBy: owner })]);
      const asked = await open(org, owner, {}, { ...userMsg('budget please'), authorUserId: owner });
      await repo.appendMessages(asked._id, org, [botMsg('budget: 9', { requestedBy: owner })]);
      const part: ConversationListPart = { scope: { access: access({ kind: 'any' }) }, archived: 'no' };
      const found = await repo.findContentCandidates({ orgId: org, userId: owner, parts: [part] }, 'budget', { sessions: 10, answers: 1, answersPerSession: 3 });
      expect(found.sessionIds).to.deep.equal([asked._id]);
      expect(found.answers.map((x) => x._id)).to.deep.equal([older!._id]);
    });

    it('listConversationUnion: one page over several parts, tagged by kind, with each part\'s count', async () => {
      const org = fx.newId(), user = fx.newId();
      const t = Date.now();
      const c = await open(org, user, { title: 'chat', lastActivityAt: t - 2 });
      const g = await open(org, user, { title: 'agent', sessionType: 'agent', agentKey: 'k', lastActivityAt: t - 1 });
      await repo.setArchived(CHAT, c._id, org, { by: user });
      await repo.setArchived(agent('k'), g._id, org, { by: user });
      // Archiving moves the activity time: set distinct ones after it, so the order below does not hang on a millisecond.
      await repo.patchTurnSession(c._id, org, { lastActivityAt: t - 2 });
      await repo.patchTurnSession(g._id, org, { lastActivityAt: t - 1 });
      const res = await repo.listConversationUnion({
        orgId: org,
        userId: user,
        parts: [
          { scope: { access: access() }, archived: 'only' },
          { scope: { access: access({ kind: 'agent' }) }, archived: 'only' },
        ],
        skip: 0,
        limit: 10,
        editionFieldsShown: false,
      });
      expect(res.counts).to.deep.equal([1, 1]);
      expect(res.rows.map((r) => [r.title, r.source])).to.deep.equal([['agent', 'agent'], ['chat', 'assistant']]);
    });

    it('listConversationUnion: a chat two parts reach is one row, tagged by its own kind, ordered before the row fields are cut', async () => {
      const org = fx.newId(), user = fx.newId();
      const older = await open(org, user, { title: 'older chat' });
      const newer = await open(org, user, { title: 'newer agent', sessionType: 'agent', agentKey: 'k' });
      for (const [s, kind] of [[older, CHAT], [newer, agent('k')]] as const) await repo.setArchived(kind, s._id, org, { by: user });
      await repo.patchTurnSession(older._id, org, { lastActivityAt: 10 });
      await repo.patchTurnSession(newer._id, org, { lastActivityAt: 20 });
      const res = await repo.listConversationUnion({
        orgId: org,
        userId: user,
        // the first part reaches both chats, the second the agent chat again
        parts: [
          { scope: { access: access({ kind: 'any' }) }, archived: 'only' },
          { scope: { access: access({ kind: 'agent' }) }, archived: 'only' },
        ],
        skip: 0,
        limit: 10,
        rowFields: ['title'],
        editionFieldsShown: false,
      });
      expect(res.rows.map((r) => [r.title, r.source])).to.deep.equal([['newer agent', 'agent'], ['older chat', 'assistant']]);
      expect(res.counts).to.deep.equal([2, 1]);
    });

    it('listConversationUnion: chats with the same activity time keep their pages (newest id first)', async () => {
      const org = fx.newId(), user = fx.newId();
      const first = await open(org, user, { title: 'a' });
      const second = await open(org, user, { title: 'b' });
      for (const s of [first, second]) {
        await repo.setArchived(CHAT, s._id, org, { by: user });
        await repo.patchTurnSession(s._id, org, { lastActivityAt: 5 });
      }
      const page = async (skip: number) =>
        (await repo.listConversationUnion({ orgId: org, userId: user, parts: [{ scope: { access: access() }, archived: 'only' }], skip, limit: 1, editionFieldsShown: false })).rows.map((r) => r._id);
      expect([...(await page(0)), ...(await page(1))]).to.deep.equal([second._id, first._id].sort().reverse());
    });

    it('findDetail, renameSession: a live session\'s detail with its counter, and a rename that moves it', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { title: 'first' });
      await repo.patchTurnSession(s._id, org, { lastActivityAt: 1, status: 'Failed', failReason: 'x', failedRunBy: user, appendError: { message: 'e1' } });
      await repo.patchTurnSession(s._id, org, { lastActivityAt: 2, appendError: { message: 'e2' } });
      const before = (await repo.findDetail(CHAT, s._id, org, { liveOnly: true }))!;
      expect(before).to.include({ _id: s._id, title: 'first', failReason: 'x', failedRunBy: user });
      expect(before.conversationErrors!.map((e) => e.message)).to.deep.equal(['e2']);
      expect(before.rev).to.be.a('number');
      expect(before).to.not.have.property('isTemporary');
      const temporary = await open(org, user, { isTemporary: true });
      expect((await repo.findDetail(CHAT, temporary._id, org))!.isTemporary).to.equal(true);
      const updatedAt = (await repo.findById(s._id))!.updatedAt;
      const renamed = await repo.renameSession(CHAT, s._id, org, 'second');
      expect(renamed).to.include({ _id: s._id, title: 'second' });
      // A rename is no activity: the chat keeps its `updatedAt`.
      expect(new Date((await repo.findById(s._id))!.updatedAt!).getTime()).to.equal(new Date(updatedAt!).getTime());
      expect((await repo.findDetail(CHAT, s._id, org))!.rev).to.equal(before.rev + 1);
      expect(await repo.renameSession(agent('k'), s._id, org, 'x')).to.equal(null);
      expect(await repo.findDetail(CHAT, s._id, fx.newId())).to.equal(null);
      await repo.setArchived(CHAT, s._id, org, { by: user });
      expect(await repo.findDetail(CHAT, s._id, org, { liveOnly: true })).to.equal(null);
      expect(await repo.findDetail(CHAT, s._id, org)).to.not.equal(null);
      expect(await repo.findLive(CHAT, s._id, org, undefined, { liveOnly: true })).to.equal(null);
    });

    it('softDeleteGranted: the chat the guard authorised, with its citations, once', async () => {
      const org = fx.newId(), user = fx.newId(), by = fx.newId();
      const meta = { orgId: org, recordId: 'r1', mimeType: 'm', recordName: 'n', origin: 'o' };
      const [cit] = await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: meta }]);
      const s = await open(org, user);
      await repo.appendMessages(s._id, org, [botMsg('a', { citations: [{ citationId: cit!._id }] })]);
      const deleted = await repo.softDeleteGranted(s._id, org, by, {});
      expect(deleted!.session).to.include({ _id: s._id, isDeleted: true });
      expect(deleted!.citationIds).to.deep.equal([cit!._id]);
      expect(await repo.softDeleteGranted(s._id, org, by, {})).to.equal(null);
      const a = await open(org, user, { sessionType: 'agent', agentKey: 'k' });
      expect(await repo.softDeleteGranted(a._id, org, by, {})).to.equal(null);
    });

    it('countByProject and listVisibleSummaries follow a list scope when given one', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), project = fx.newId();
      const visible = await open(org, owner, { title: 'visible', projectId: project, projectVisibility: 'project' });
      const own = await open(org, reader, { title: 'own', projectId: project, projectVisibility: 'private' });
      await open(org, owner, { title: 'private', projectId: project, projectVisibility: 'private' });
      const scope = { access: { kind: 'any' as const, owned: true, shareRows: true, projectIds: [project] } };
      expect((await repo.countByProject(org, reader, [project], scope)).get(project)).to.equal(2);
      expect((await repo.countByProject(org, reader, [project], { access: { ...scope.access, projectIds: [] } })).get(project)).to.equal(1);
      expect((await repo.listVisibleSummaries(org, reader, [visible._id, own._id], [project], scope)).map((r) => r.title).sort()).to.deep.equal(['own', 'visible']);
    });

    it('listVisibleSummaries applies every part of a non-default list rule, not only its projects', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), project = fx.newId();
      const own = await open(org, reader, { title: 'own' });
      const ownAgent = await open(org, reader, { title: 'own agent', sessionType: 'agent', agentKey: 'k' });
      const otherAgent = await open(org, reader, { title: 'other agent', sessionType: 'agent', agentKey: 'j' });
      const shared = await open(org, owner, { title: 'shared' });
      await repo.setSharing(CHAT, shared._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      const inProject = await open(org, owner, { title: 'in project', projectId: project, projectVisibility: 'project' });
      const ids = [own._id, ownAgent._id, otherAgent._id, shared._id, inProject._id];
      const titles = async (access: ListAccess) =>
        (await repo.listVisibleSummaries(org, reader, ids, [project], { access })).map((r) => r.title).sort();
      const all: ListAccess = { kind: 'any', owned: true, shareRows: true, projectIds: [project] };
      expect(await titles(all)).to.deep.equal(['in project', 'other agent', 'own', 'own agent', 'shared']);
      expect(await titles({ ...all, owned: false })).to.deep.equal(['in project', 'shared']);
      expect(await titles({ ...all, shareRows: false })).to.deep.equal(['in project', 'other agent', 'own', 'own agent']);
      expect(await titles({ ...all, projectIds: [] })).to.deep.equal(['other agent', 'own', 'own agent', 'shared']);
      expect(await titles({ ...all, kind: 'chat' })).to.deep.equal(['in project', 'own', 'shared']);
      expect(await titles({ ...all, kind: 'agent', agentKey: 'k' })).to.deep.equal(['own agent']);
      expect(await titles({ kind: 'any', owned: false, shareRows: false, projectIds: [] })).to.deep.equal([]);
    });

    // An archived chat is listed only where the archive can open it: for its owner, and for people an assistant chat is
    // shared with, however the list reached it (here through its project); never for other project members.
    it('listVisibleSummaries lists an archived project chat to the people it is shared with, and to no other member', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId(), member = fx.newId(), project = fx.newId();
      const chat = await open(org, owner, { title: 'archived chat', projectId: project, projectVisibility: 'project' });
      const agentChat = await open(org, owner, { title: 'archived agent chat', sessionType: 'agent', agentKey: 'k', projectId: project, projectVisibility: 'project' });
      await repo.setSharing(CHAT, chat._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      await repo.setSharing(agent('k'), agentChat._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      await repo.setArchived(CHAT, chat._id, org, { by: owner });
      await repo.setArchived(agent('k'), agentChat._id, org, { by: owner });
      const viaProject: ListAccess = { kind: 'any', owned: false, shareRows: false, projectIds: [project] };
      const titles = async (user: string) =>
        (await repo.listVisibleSummaries(org, user, [chat._id, agentChat._id], [project], { access: viaProject })).map((r) => r.title);
      expect(await titles(reader), 'shared with them').to.deep.equal(['archived chat']);
      expect(await titles(member), 'another project member').to.deep.equal([]);
      // A member row left on a chat that is no longer shared opens nothing, so it lists nothing either.
      await repo.setSharing(CHAT, chat._id, { isShared: false, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      expect(await titles(reader), 'no longer shared').to.deep.equal([]);
    });

    it('listMessages narrows to the message types asked for', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await repo.appendMessages(s._id, org, [botMsg('a'), userMsg('q2'), botMsg('b')]);
      const rows = await repo.listMessages(s._id, { orgId: org, messageTypes: ['bot_response'], order: 'desc', limit: 1 });
      expect(rows.map((r) => r.dto.content)).to.deep.equal(['b']);
      const before = await repo.listMessages(s._id, { orgId: org, messageTypes: ['user_query'], maxSeq: 2 });
      expect(before.map((r) => r.dto.content)).to.deep.equal(['hi']);
    });

    it('an access policy\'s own conditions and changes: applied where the store keeps them, else refused', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { title: 'mine' });
      const editionFilter = { $and: [{ userId: user }] };
      if (fx.editionPolicies) {
        expect((await repo.findLive(CHAT, s._id, org, undefined, { editionFilter }))!._id).to.equal(s._id);
        expect((await list(org, user, { scope: { editionFilter }, archived: 'any' })).rows.map((r) => r.title)).to.deep.equal(['mine']);
        expect(await repo.applyEditionUpdate(CHAT, s._id, org, { $set: { title: 'policy' } })).to.include({ title: 'policy' });
      } else {
        await Promise.resolve().then(() => repo.findLive(CHAT, s._id, org, undefined, { editionFilter })).then(
          () => expect.fail('expected a refusal'),
          (e: Error) => expect(e.message).to.match(/not supported/),
        );
        await Promise.resolve().then(() => list(org, user, { scope: { editionFilter }, archived: 'any' })).then(
          () => expect.fail('expected a refusal'),
          (e: Error) => expect(e.message).to.match(/not supported/),
        );
        await Promise.resolve().then(() => repo.applyEditionUpdate(CHAT, s._id, org, { $set: { title: 'policy' } })).then(
          () => expect.fail('expected a refusal'),
          (e: Error) => expect(e.message).to.match(/not supported/),
        );
      }
    });
  });

  describe('search and archive inputs', () => {
    it('findIdsByContent matches the text of the owner’s questions and answers in their own chats', async () => {
      const org = fx.newId(), owner = fx.newId();
      const s = await open(org, owner, {}, userMsg('alpha topic'));
      await repo.appendMessages(s._id, org, [botMsg('beta topic')]);
      const hit = async (text: string) => (await repo.findIdsByContent(org, owner, text)).ids;
      expect(await hit('alpha')).to.deep.equal([s._id]);
      expect(await hit('beta')).to.deep.equal([s._id]);
      expect(await hit('gamma')).to.deep.equal([]);
    });

    it('findIdsByContent never matches the messages of a chat someone else owns, shared or not', async () => {
      const org = fx.newId(), owner = fx.newId(), reader = fx.newId();
      const s = await open(org, owner, {}, userMsg('what is the figure'));
      await repo.appendMessages(s._id, org, [botMsg('the hidden figure is 42')]);
      await repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      expect((await repo.findIdsByContent(org, reader, 'hidden figure')).ids).to.deep.equal([]);
      expect((await repo.findIdsByContent(org, owner, 'hidden figure')).ids).to.deep.equal([s._id]);
    });

    it('findIdsByContent leaves tool output out', async () => {
      const org = fx.newId(), owner = fx.newId();
      const s = await open(org, owner, {}, userMsg('look it up'));
      await repo.appendMessages(s._id, org, [{ ...botMsg('raw tool output'), messageType: 'tool_call' }]);
      expect((await repo.findIdsByContent(org, owner, 'raw tool')).ids).to.deep.equal([]);
    });

    it('findIdsByContent reports when the search was cut short by its limit', async () => {
      const org = fx.newId(), owner = fx.newId();
      for (let i = 0; i < 3; i++) await open(org, owner, {}, userMsg(`needle ${i}`));
      const cut = await repo.findIdsByContent(org, owner, 'needle', 2);
      expect(cut.ids).to.have.length(2);
      expect(cut.truncated).to.equal(true);
      for (const limit of [3, 10]) {
        const whole = await repo.findIdsByContent(org, owner, 'needle', limit);
        expect(whole.ids).to.have.length(3);
        expect(whole.truncated).to.equal(false);
      }
    });

    it('listArtifactMarkerContents returns the text of messages up to a seq that carry an artifact marker', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, userMsg('plain'));
      await repo.appendMessages(s._id, org, [botMsg('see ::artifact[a1] here'), botMsg('and ::artifact[b2]')]);
      expect(await repo.listArtifactMarkerContents(s._id, org, 2)).to.deep.equal(['see ::artifact[a1] here']);
      // In message order, on both stores.
      expect(await repo.listArtifactMarkerContents(s._id, org, 3)).to.deep.equal(['see ::artifact[a1] here', 'and ::artifact[b2]']);
      expect(await repo.listArtifactMarkerContents(s._id, fx.newId(), 3)).to.deep.equal([]);
    });

    it("listArtifactMarkerContents returns the owner's own messages, whichever field names who wrote one", async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const s = await open(org, user, {}, userMsg('plain'));
      const by = (word: string, over: object) => botMsg(`::artifact[${word}](x)`, over as Partial<NewMessage>);
      await repo.appendMessages(s._id, org, [
        by('unnamed', {}),
        by('asked', { requestedBy: user }),
        by('sent', { senderId: user }),
        by('others-asked', { requestedBy: other }),
        by('others-sent', { senderId: other }),
        // A copied message names who asked in the chat it came from; the copy is its owner's.
        by('copied', { requestedBy: other, copied: true }),
      ]);
      const found = await repo.listArtifactMarkerContents(s._id, org, 100);
      expect(found.map((text) => /\[(.*?)\]/.exec(text)?.[1])).to.deep.equal(['unnamed', 'asked', 'sent', 'copied']);
    });

    it('searchArchived merges archived chats and agent chats, counting each', async () => {
      const org = fx.newId(), user = fx.newId();
      const c = await open(org, user, { title: 'budget chat' });
      const a = await open(org, user, { title: 'budget agent', sessionType: 'agent', agentKey: 'k1', conversationSource: 'agent_chat' });
      const gone = await open(org, user, { title: 'budget old', sessionType: 'agent', agentKey: 'k2', conversationSource: 'agent_chat' });
      await repo.setArchived(CHAT, c._id, org, { by: user });
      await repo.setArchived(agent('k1'), a._id, org, { by: user });
      await repo.setArchived(agent('k2'), gone._id, org, { by: user });
      const res = await repo.searchArchived({ orgId: org, userId: user, escapedSearch: 'budget', contentMatchIds: [], deletedAgentKeys: ['k2'], skip: 0, limit: 10 });
      expect(res.assistantCount).to.equal(1);
      expect(res.agentCount).to.equal(1);
      expect(res.rows.map((r) => r.source).sort()).to.deep.equal(['agent', 'assistant']);
      expect(res.rows[0]!._id).to.match(HEX);
      expect(res.rows[0]).to.not.have.property('sessionType');
    });

    it('listArchivedAgentGroups groups by agent, newest group first, with per-agent totals', async () => {
      const org = fx.newId(), user = fx.newId();
      for (const [k, t] of [['g1', 10], ['g1', 20], ['g2', 30]] as const) {
        const s = await open(org, user, { sessionType: 'agent', agentKey: k, conversationSource: 'agent_chat', lastActivityAt: t });
        await repo.setArchived(agent(k), s._id, org, { by: user });
      }
      const res = await repo.listArchivedAgentGroups({ orgId: org, userId: user, deletedAgentKeys: null, agentSkip: 0, agentLimit: 10, chatsPerAgent: 1 });
      expect(res.totalAgents).to.equal(2);
      expect(res.groups.map((g) => g.agentKey)).to.have.members(['g1', 'g2']);
      const g1 = res.groups.find((g) => g.agentKey === 'g1')!;
      expect(g1.totalCount).to.equal(2);
      expect(g1.conversations).to.have.length(1);
    });

    it('listAgentSharedWithMe and listVisibleSummaries', async () => {
      const org = fx.newId(), owner = fx.newId(), viewer = fx.newId(), project = fx.newId();
      const a = await open(org, owner, { sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      await repo.setSharing(agent('ag'), a._id, { isShared: true, sharedWith: [{ userId: viewer, accessLevel: 'read' }] });
      const shared = await repo.listAgentSharedWithMe({ orgId: org, userId: viewer, agentKey: 'ag', sort: { _id: -1 }, skip: 0, limit: 10 });
      expect(shared.map((r) => r._id)).to.deep.equal([a._id]);
      expect(shared[0]).to.not.have.property('sharedWith');
      const c = await open(org, owner, { title: 'T', projectId: project, projectVisibility: 'project' });
      const hidden = await open(org, owner, { title: 'H' });
      const titles = await repo.listVisibleSummaries(org, viewer, [c._id, hidden._id], [project]);
      expect(titles.map((t) => t._id)).to.deep.equal([c._id]);
      expect(titles[0]).to.include({ title: 'T', projectId: project });
    });

    it('listVisibleSummaries says which agent and project a chat belongs to', async () => {
      const org = fx.newId(), owner = fx.newId(), project = fx.newId();
      const agentChat = await open(org, owner, { title: 'A', sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      const plain = await open(org, owner, { title: 'P' });
      const rows = await repo.listVisibleSummaries(org, owner, [agentChat._id, plain._id], [project]);
      const byId = new Map(rows.map((r) => [r._id, r]));
      expect(byId.get(agentChat._id)).to.include({ title: 'A', sessionType: 'agent', agentKey: 'ag' });
      expect(byId.get(plain._id)).to.include({ title: 'P' });
      expect(byId.get(plain._id)).to.not.have.property('agentKey');
    });

    it('listVisibleSummaries lists an archived chat only where the archive can open it', async () => {
      const org = fx.newId(), owner = fx.newId(), viewer = fx.newId(), member = fx.newId(), project = fx.newId();
      const share = { isShared: true, sharedWith: [{ userId: viewer, accessLevel: 'read' as const }] };
      const assistant = await open(org, owner, { title: 'assistant' });
      await repo.setSharing(CHAT, assistant._id, share);
      await repo.setArchived(CHAT, assistant._id, org, { by: owner });
      const agentChat = await open(org, owner, { title: 'agent', sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      await repo.setSharing(agent('ag'), agentChat._id, share);
      await repo.setArchived(agent('ag'), agentChat._id, org, { by: owner });
      const inProject = await open(org, owner, { title: 'project', projectId: project, projectVisibility: 'project' });
      await repo.setArchived(CHAT, inProject._id, org, { by: owner });
      const ids = [assistant._id, agentChat._id, inProject._id];
      const seenBy = async (who: string) => (await repo.listVisibleSummaries(org, who, ids, [project])).map((r) => r.title).sort();

      expect(await seenBy(owner)).to.deep.equal(['agent', 'assistant', 'project']);
      expect(await seenBy(viewer)).to.deep.equal(['assistant']); // not the archived agent chat
      expect(await seenBy(member)).to.deep.equal([]); // project members cannot open an archived chat
      const archived = (await repo.listVisibleSummaries(org, owner, [assistant._id], [project]))[0];
      expect(archived!.isArchived).to.equal(true);
    });

    it('getCitations filters by org and drops __v', async () => {
      const org = fx.newId();
      const [c] = await repo.createCitations([{ content: 'x', chunkIndex: 0, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId: 'r', recordName: 'n', origin: 'o' } }]);
      expect((await repo.getCitations([c!._id], org)).map((r) => r._id)).to.deep.equal([c!._id]);
      expect(await repo.getCitations([c!._id], fx.newId())).to.deep.equal([]);
      expect(await repo.getCitations([], org)).to.deep.equal([]);
      expect((await repo.getCitations([c!._id], org))[0]).to.not.have.property('__v');
    });
  });

  describe('the agent harness fields (WP109-FU-2)', () => {
    const LEDGER = { seq: 0, digest: 'd0' };
    const harnessFields = (sender: string): Partial<NewMessage> => ({
      senderId: sender,
      runId: 'run-1',
      errorCode: 'mcp_tool_withdrawn',
      errorServers: ['Jira'],
      errorStop: { scope: 'org', reason: 'maintenance' },
      truncatedBy: 'budget',
      budgetScope: 'pool-a',
      runOutcome: { kind: 'failed', closing: 'stopped' } as unknown as NewMessage['runOutcome'],
      notFound: { subject: 'the Q3 plan', line: 'I could not find the Q3 plan.' } as unknown as NewMessage['notFound'],
      limits: { items: [{ kind: 'clone', target: 'github.com/acme/x' }] } as unknown as NewMessage['limits'],
      copied: true,
      foreignTurn: true,
      label: { complete: true, sources: [{ kind: 'record', recordId: 'r-1' }] } as unknown as NewMessage['label'],
    });

    it('keeps every harness field of a message and reads its label only when asked', async () => {
      const org = fx.newId(), user = fx.newId(), sender = fx.newId();
      const s = await open(org, user);
      const command = { name: 'review', version: '1', contentDigest: 'c', args: { a: '1' }, typed: '/review', owner: 'builtin' };
      await repo.appendMessages(s._id, org, [
        botMsg('answer', harnessFields(sender)),
        { ...userMsg('q'), command, runId: 'run-2' } as NewMessage,
      ]);
      const [plain] = (await repo.listMessages(s._id, { orgId: org, afterSeq: 1 })).map((r) => r.dto);
      expect(plain).to.include({ senderId: sender, runId: 'run-1', errorCode: 'mcp_tool_withdrawn', truncatedBy: 'budget', budgetScope: 'pool-a', copied: true, foreignTurn: true });
      expect(plain!.errorServers).to.deep.equal(['Jira']);
      expect(plain!.errorStop).to.deep.equal({ scope: 'org', reason: 'maintenance' });
      expect(plain!.runOutcome).to.deep.equal({ kind: 'failed', closing: 'stopped' });
      // R45-MIGR: the not-found fact and the run's limits are kept on PostgreSQL as on MongoDB
      expect(plain!.notFound).to.deep.equal({ subject: 'the Q3 plan', line: 'I could not find the Q3 plan.' });
      expect(plain!.limits).to.deep.equal({ items: [{ kind: 'clone', target: 'github.com/acme/x' }] });
      expect(plain).to.not.have.property('label');
      const labelled = (await repo.listMessages(s._id, { orgId: org, withLabels: true, afterSeq: 1 })).map((r) => r.dto);
      expect(labelled[0]!.label).to.deep.equal({ complete: true, sources: [{ kind: 'record', recordId: 'r-1' }] });
      expect(labelled[1]!.command).to.deep.include({ name: 'review', typed: '/review', owner: 'builtin' });
      expect(labelled[1]!.runId, 'a question names the run that answers it').to.equal('run-2');
      expect(labelled[1]).to.not.have.property('label');
      const found = await repo.findMessage(s._id, org, plain!._id);
      expect(found).to.include({ senderId: sender, runId: 'run-1' });
      expect(found).to.not.have.property('label');
    });

    describe('a question sent with what its thread says', () => {
      const THREAD = `${THREAD_LINES_OPEN}\nBot: 25 days.\n\n${TYPED_AFTER_LINES}`;
      const asked = (query: string, over: object = {}) => ({ ...buildUserQueryMessage(query), ...over }) as unknown as NewMessage;
      const marksOf = async (org: string, session: string, withLabels = true) =>
        (await repo.listMessages(session, { orgId: org, withLabels })).map((r) => r.dto.carriedThread ?? null);

      it('keeps the typed words and that there were others, which only a read of the labels gives', async () => {
        const org = fx.newId(), user = fx.newId(), next = fx.newId();
        const s = await open(org, user, {}, asked('typed only'));
        const [question] = await repo.appendMessages(s._id, org, [asked(`${THREAD}and sick leave?`), botMsg('ten days')]);
        expect(question).to.include({ content: 'and sick leave?' });
        expect(question).to.not.have.property('carriedThread');
        expect(await marksOf(org, s._id)).to.deep.equal([null, true, null]);
        expect(await marksOf(org, s._id, false)).to.deep.equal([null, null, null]);
        expect(await repo.findMessage(s._id, org, question!._id)).to.not.have.property('carriedThread');
        for (const { dto } of (await repo.listMessagesOfSessions([s._id], { orgId: org })).get(s._id)!)
          expect(dto).to.not.have.property('carriedThread');
        const edited = await repo.updateUserQueryContent(question!._id, org, s._id, 'and unpaid leave?');
        expect(edited).to.include({ content: 'and unpaid leave?' });
        expect(edited).to.not.have.property('carriedThread');
        expect(await marksOf(org, s._id), 'edited').to.deep.equal([null, true, null]);
        expect(await repo.transferOwners(org, [s._id], user, next)).to.deep.equal([s._id]);
        expect(await marksOf(org, s._id), 'handed over').to.deep.equal([null, true, null]);
        // One stored with the words, as before, says so once they are gone; one that was only typed does not.
        const [old, typed] = await repo.appendMessages(s._id, org, [userMsg(`${THREAD}and sick leave?`), asked('typed too')]);
        await repo.updateUserQueryContent(old!._id, org, s._id, null);
        expect(await marksOf(org, s._id), 'its words kept').to.deep.equal([null, true, null, null, null]);
        await repo.updateUserQueryContent(old!._id, org, s._id, 'and unpaid leave?');
        await repo.updateUserQueryContent(typed!._id, org, s._id, 'typed again');
        expect(await marksOf(org, s._id), 'its words replaced').to.deep.equal([null, true, null, true, null]);
      });

      for (const [what, message] of [
        ['a question so marked', () => asked(`${THREAD}and sick leave?`)],
        ['a question stored with the words, as before', () => userMsg(`${THREAD}and sick leave?`)],
        ['an answer whose run took in a message with them', () => botMsg('ten days', { parts: [{ type: 'user_input', content: `${THREAD}and sick leave?`, messageSeq: 1 }] } as never)],
      ] as const)
        it(`threadTextReached: ${what} counts, in its own chat and org alone`, async () => {
          const org = fx.newId(), user = fx.newId();
          const s = await open(org, user, {}, asked('typed only')), other = await open(org, user, {}, asked('typed only'));
          await repo.appendMessages(s._id, org, [botMsg('ok', { parts: [{ type: 'user_input', content: 'also typed', messageSeq: 1 }, { type: 'text', content: THREAD }] } as never)]);
          const [typed] = await repo.appendMessages(s._id, org, [asked('typed too')]);
          await repo.retireMessages(s._id, org, [typed!._id], user);
          expect(await repo.threadTextReached(org, s._id), 'removed, typed alone').to.equal(false);
          const [row] = await repo.appendMessages(s._id, org, [message()]);
          expect(await repo.threadTextReached(org, s._id)).to.equal(true);
          expect(await repo.threadTextReached(org, other._id)).to.equal(false);
          expect(await repo.threadTextReached(fx.newId(), s._id)).to.equal(false);
          expect(await repo.threadTextReached(org, 'not-an-id')).to.equal(false);
          await repo.retireMessages(s._id, org, [row!._id], user);
          expect(await repo.threadTextReached(org, s._id), 'removed').to.equal(true);
        });
    });

    it('a replaced message carries the harness fields of its replacement only', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const [m] = await repo.appendMessages(s._id, org, [botMsg('first', harnessFields(fx.newId()))]);
      await repo.replaceMessage(m!._id, org, botMsg('second', { runId: 'run-2' }));
      const [row] = (await repo.listMessages(s._id, { orgId: org, withLabels: true, afterSeq: 1 })).map((r) => r.dto);
      expect(row).to.include({ content: 'second', runId: 'run-2' });
      for (const gone of ['senderId', 'errorCode', 'copied', 'label']) expect(row).to.not.have.property(gone);
    });

    it('listMessages after a seq is a keyset page, in either order', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, userMsg('m1'));
      await repo.appendMessages(s._id, org, [botMsg('m2'), userMsg('m3'), botMsg('m4')]);
      const page = await repo.listMessages(s._id, { orgId: org, afterSeq: 2, limit: 1 });
      expect(page.map((r) => r.dto.content)).to.deep.equal(['m3']);
      const desc = await repo.listMessages(s._id, { orgId: org, afterSeq: 2, order: 'desc' });
      expect(desc.map((r) => r.dto.content)).to.deep.equal(['m4', 'm3']);
    });

    it('a session keeps its executor pin, ledger and seq counter, which no other read returns', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await repo.createSession({ orgId: org, userId: user, initiator: user, lastActivityAt: 5, status: 'Inprogress', sessionType: 'agent', agentKey: 'ag', harnessVersion: 'durable-v1', harnessLedger: LEDGER });
      await repo.appendMessages(s._id, org, [userMsg('a'), botMsg('b')]);
      const row = await repo.findHarnessSession(s._id, org);
      expect(row).to.deep.include({ sessionType: 'agent', nextSeq: 2, harnessVersion: 'durable-v1', harnessLedger: LEDGER });
      expect(row!.session).to.include({ _id: s._id, orgId: org, userId: user, agentKey: 'ag' });
      expect(row!.session.sharedWith).to.deep.equal([]);
      expect(row).to.not.have.property('erasureRequestedAt');
      const plain = await repo.findById(s._id);
      for (const hidden of ['harnessVersion', 'harnessLedger', 'nextSeq']) expect(plain).to.not.have.property(hidden);
      expect(await repo.findHarnessSession(s._id, fx.newId())).to.equal(null);
      expect(await repo.findHarnessSession('not-an-id', org)).to.equal(null);
    });

    it('setHarnessFields writes only the fields given, and finds nothing for another org', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, { lastActivityAt: 5 });
      expect(await repo.findHarnessSession(s._id, org)).to.not.have.property('harnessVersion');
      expect(await repo.setHarnessFields(s._id, org, { harnessVersion: 'durable-v1', harnessLedger: { seq: 1, digest: 'x', diverged: true }, status: 'Complete', lastActivityAt: 9 })).to.equal(true);
      expect(await repo.setHarnessFields(s._id, org, { erasureRequestedAt: 77 })).to.equal(true);
      const row = await repo.findHarnessSession(s._id, org);
      expect(row).to.deep.include({ harnessVersion: 'durable-v1', harnessLedger: { seq: 1, digest: 'x', diverged: true }, erasureRequestedAt: 77 });
      expect(row!.session).to.include({ status: 'Complete', lastActivityAt: 9 });
      expect(await repo.setHarnessFields(fx.newId(), org, { status: 'Complete' })).to.equal(false);
    });

    it('a pin read for update inside a unit of work commits with the unit, and rolls back with it', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await uow.run(async (tx) => {
        const locked = await repo.findHarnessSession(s._id, org, { forUpdate: true }, tx);
        expect(locked!.nextSeq).to.equal(1);
        await repo.setHarnessFields(s._id, org, { harnessVersion: 'durable-v1' }, tx);
      }, { org });
      expect((await repo.findHarnessSession(s._id, org))!.harnessVersion).to.equal('durable-v1');
      const other = await open(org, user);
      try {
        await uow.run(async (tx) => {
          await repo.setHarnessFields(other._id, org, { harnessVersion: 'durable-v1' }, tx);
          throw new Error('boom');
        }, { org });
      } catch {
        /* expected */
      }
      if (fx.transactional) expect(await repo.findHarnessSession(other._id, org)).to.not.have.property('harnessVersion');
    });

    describe("appendDurableRows: a durable run's rows, its state and its ledger, in one unit of work", () => {
      const durable = (org: string, user: string, over: Partial<NewSession> = {}) =>
        repo.createSession({ orgId: org, userId: user, initiator: user, lastActivityAt: 5, status: 'Inprogress', sessionType: 'chat', harnessVersion: 'durable-v1', harnessLedger: LEDGER, ...over });
      const stepLedger = (ledger: { seq: number; digest: string }, lastSeq: number, rows: ReadonlyArray<{ seq: number; content: string }>) => ({
        seq: lastSeq + rows.length,
        digest: `${ledger.digest}+${rows.map((r) => `${String(r.seq)}:${r.content}`).join(',')}`,
      });
      const contents = async (org: string, sessionId: string) =>
        (await repo.listMessages(sessionId, { orgId: org })).map((r) => [r.dto.seq, r.dto.content]);

      it('appends after the last row and stores the ledger the caller computes from the rows as stored', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        await repo.appendMessages(s._id, org, [userMsg('first')]);
        const stored = await uow.run(
          (tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q'), botMsg('a')], { scope: { actorId: user, collaborator: false }, ledgerAfter: stepLedger }, tx),
          { org },
        );
        expect(stored!.map((r) => [r.seq, r.content])).to.deep.equal([[2, 'q'], [3, 'a']]);
        for (const row of stored!) expect(row._id).to.match(HEX);
        expect(await contents(org, s._id)).to.deep.equal([[1, 'first'], [2, 'q'], [3, 'a']]);
        const row = await repo.findHarnessSession(s._id, org);
        expect(row!.nextSeq).to.equal(3);
        expect(row!.harnessLedger).to.deep.equal({ seq: 3, digest: 'd0+2:q,3:a' });
      });

      it('takes the counters the unit already holds, and leaves a session with no ledger unledgered', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user, { harnessLedger: undefined });
        const at = await repo.findHarnessSession(s._id, org);
        await uow.run(
          (tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q')], { accounted: { lastSeq: at!.nextSeq, ledger: null, rev: at!.session.rev ?? 0 }, ledgerAfter: () => { throw new Error('no ledger to extend'); } }, tx),
          { org },
        );
        expect(await contents(org, s._id)).to.deep.equal([[1, 'q']]);
        expect(await repo.findHarnessSession(s._id, org)).to.not.have.property('harnessLedger');
      });

      it("writes only the session the scope admits: none for another person's, a deleted one, or another kind", async () => {
        const org = fx.newId(), user = fx.newId(), other = fx.newId();
        const s = await durable(org, user);
        const deleted = await durable(org, user);
        await repo.softDelete(deleted._id, actor(org, user));
        const append = (sessionId: string, scope: { actorId: string; collaborator: boolean; agentKey?: string }) =>
          uow.run((tx) => repo.appendDurableRows({ sessionId, orgId: org }, [userMsg('q')], { scope, ledgerAfter: stepLedger }, tx), { org });
        expect(await append(s._id, { actorId: other, collaborator: false })).to.equal(null);
        expect(await append(deleted._id, { actorId: user, collaborator: false })).to.equal(null);
        expect(await append(s._id, { actorId: user, collaborator: false, agentKey: 'ag' })).to.equal(null);
        // Another org naming the session: no session there (MongoDB), or refused as not the unit's org (PostgreSQL).
        const elsewhere = await uow
          .run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: fx.newId() }, [userMsg('q')], { ledgerAfter: stepLedger }, tx), { org })
          .catch(() => null);
        expect(elsewhere).to.equal(null);
        expect(await contents(org, s._id)).to.deep.equal([]);
        // A collaborator's run writes the session admission bound it to.
        expect(await append(s._id, { actorId: other, collaborator: true })).to.have.length(1);
      });

      it('a deleted session takes no rows, with no scope or with held counters', async () => {
        const org = fx.newId(), user = fx.newId();
        const deleted = await durable(org, user);
        const at = (await repo.findHarnessSession(deleted._id, org))!;
        await repo.softDelete(deleted._id, actor(org, user));
        const held = { lastSeq: at.nextSeq, ledger: at.harnessLedger ?? null, rev: at.session.rev ?? 0 };
        expect(await uow.run((tx) => repo.appendDurableRows({ sessionId: deleted._id, orgId: org }, [userMsg('q')], { ledgerAfter: stepLedger }, tx), { org })).to.equal(null);
        expect(await uow.run((tx) => repo.appendDurableRows({ sessionId: deleted._id, orgId: org }, [userMsg('q')], { accounted: held, ledgerAfter: stepLedger }, tx), { org })).to.equal(null);
        expect(await contents(org, deleted._id)).to.deep.equal([]);
      });

      it('a second append in one unit with the counters the first already used is refused as a conflict', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        const at = (await repo.findHarnessSession(s._id, org))!;
        const held = { lastSeq: at.nextSeq, ledger: at.harnessLedger ?? null, rev: at.session.rev ?? 0 };
        let first: Array<{ content?: string }> | null = null;
        const refused = await uow
          .run(async (tx) => {
            first = await repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q')], { accounted: held, ledgerAfter: stepLedger }, tx);
            // Escapes the unit, so a transactional store takes the first append back with it.
            await repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('again')], { accounted: held, ledgerAfter: stepLedger }, tx);
          }, { org })
          .then(() => null, (e: unknown) => e);
        expect((first as Array<{ content?: string }> | null)?.map((m) => m.content), 'the first append ran').to.deep.equal(['q']);
        expect(refused, 'the second is a conflict the caller retries').to.be.instanceOf(ConflictError);
      });

      it('saves the citations the answer names, and none when no session matches', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        const cite = (id: string) => ({ id, content: 'c1', chunkIndex: 0, citationType: 't', metadata: { orgId: org, mimeType: 'm', recordId: 'r1', recordName: 'n', origin: 'o' } });
        let built = 0;
        const rows = (id: string) => ({
          citations: [cite(id)],
          build: (saved: Array<{ _id: string }>) => {
            built += 1;
            return [botMsg('a', { citations: saved.map((c) => ({ citationId: c._id })) })];
          },
        });
        const refusedId = fx.newId(), missingId = fx.newId();
        expect(await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, rows(refusedId), { scope: { actorId: fx.newId(), collaborator: false }, ledgerAfter: stepLedger }, tx), { org })).to.equal(null);
        expect(await uow.run((tx) => repo.appendDurableRows({ sessionId: fx.newId(), orgId: org }, rows(missingId), { accounted: { lastSeq: 0, ledger: null, rev: 0 }, ledgerAfter: stepLedger }, tx), { org })).to.equal(null);
        expect(built).to.equal(0);
        expect(await repo.getCitations([refusedId, missingId], org), 'no citation of a refused write').to.deep.equal([]);
        const savedId = fx.newId();
        const [answer] = (await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, rows(savedId), { scope: { actorId: user, collaborator: false }, ledgerAfter: stepLedger }, tx), { org }))!;
        expect((answer!.citations ?? []).map((c) => String(c.citationId))).to.deep.equal([savedId]);
        expect((await repo.getCitations([savedId], org)).map((c) => c.content)).to.deep.equal(['c1']);
      });

      it('stamps each row with its own change, past the ones before, and moves the session past them', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        await repo.appendMessages(s._id, org, [userMsg('first')]);
        const before = (await repo.findHarnessSession(s._id, org))!.session.rev ?? 0;
        const stored = (await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q'), botMsg('a'), botMsg('b')], { scope: { actorId: user, collaborator: false }, ledgerAfter: stepLedger }, tx), { org }))!;
        const stamps = (await repo.listMessages(s._id, { orgId: org })).slice(1).map((r) => r.dto.changeRev as number);
        expect(stored.map((r) => r.changeRev)).to.deep.equal(stamps);
        expect(stamps.every((stamp, i) => typeof stamp === 'number' && stamp > before && (i === 0 || stamp > stamps[i - 1]!)), String(stamps)).to.equal(true);
        expect((await repo.findHarnessSession(s._id, org))!.session.rev).to.be.at.least(Math.max(...stamps));
      });

      it('refuses counters that are no longer the session\'s, and writes nothing past them', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        const at = (await repo.findHarnessSession(s._id, org))!;
        const held = { lastSeq: at.nextSeq, ledger: at.harnessLedger ?? null, rev: at.session.rev ?? 0 };
        await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q')], { accounted: held, ledgerAfter: stepLedger }, tx), { org });
        // The same counters again, as a retried attempt would hold them.
        const stale = await uow
          .run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('again')], { accounted: held, ledgerAfter: stepLedger }, tx), { org })
          .then(() => 'written', () => 'refused');
        expect(stale).to.equal('refused');
        expect(await contents(org, s._id)).to.deep.equal([[1, 'q']]);
        expect((await repo.findHarnessSession(s._id, org))!.harnessLedger).to.deep.equal({ seq: 1, digest: 'd0+1:q' });
      });

      it('refuses stale counters on an append of no rows too, and leaves the ledger as it was', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        const at = (await repo.findHarnessSession(s._id, org))!;
        const held = { lastSeq: at.nextSeq, ledger: at.harnessLedger ?? null, rev: at.session.rev ?? 0 };
        await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q')], { accounted: held, ledgerAfter: stepLedger }, tx), { org });
        const stale = await uow
          .run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [], { accounted: held, ledgerAfter: stepLedger, state: { status: 'Complete' } }, tx), { org })
          .then(() => 'written', () => 'refused');
        expect(stale).to.equal('refused');
        expect((await repo.findHarnessSession(s._id, org))!.harnessLedger).to.deep.equal({ seq: 1, digest: 'd0+1:q' });
      });

      it("stamps rows from the session's current change counter when held counters predate a rename", async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        const at = (await repo.findHarnessSession(s._id, org))!;
        const held = { lastSeq: at.nextSeq, ledger: at.harnessLedger ?? null, rev: at.session.rev ?? 0 };
        expect(await asOrg(org, user, () => repo.renameSession(CHAT, s._id, org, 'renamed'))).to.not.equal(null);
        const renamed = (await repo.findHarnessSession(s._id, org))!.session.rev ?? 0;
        expect(renamed, 'a rename moves the change counter').to.be.greaterThan(held.rev);
        const [row] = (await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q')], { accounted: held, ledgerAfter: stepLedger }, tx), { org }))!;
        expect(row!.changeRev).to.be.greaterThan(renamed);
        expect((await repo.findHarnessSession(s._id, org))!.session.rev).to.equal(row!.changeRev);
      });

      it('a ledger that cannot be computed leaves the session as it was', async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        class LedgerFailed extends Error {}
        let called = 0;
        const failed = await uow
          .run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [userMsg('q')], { scope: { actorId: user, collaborator: false }, ledgerAfter: () => { called += 1; throw new LedgerFailed('ledger'); } }, tx), { org })
          .then(() => null, (e: unknown) => e);
        expect(called, 'the ledger was asked for').to.equal(1);
        expect(failed, 'the rejection is the ledger callback\'s').to.be.instanceOf(LedgerFailed);
        // MongoDB asks for the ledger before it writes anything; PostgreSQL takes back what it wrote: either way nothing stays.
        expect(await contents(org, s._id)).to.deep.equal([]);
        const row = (await repo.findHarnessSession(s._id, org))!;
        expect(row.nextSeq).to.equal(0);
        expect(row.harnessLedger).to.deep.equal(LEDGER);
      });

      it("applies the run's state with the rows, its asker included; null clears the reason; a state alone writes no row", async () => {
        const org = fx.newId(), user = fx.newId(), asker = fx.newId();
        const s = await durable(org, user);
        await uow.run(
          (tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [botMsg('failed')], {
            scope: { actorId: user, collaborator: false },
            ledgerAfter: stepLedger,
            state: { status: 'Failed', lastActivityAt: 77, failReason: 'why', failedRunBy: asker, modelInfo: { modelName: 'm1' }, appendError: { message: 'why', errorType: 'run_failed', requestedBy: asker } },
          }, tx),
          { org },
        );
        const row = await repo.findHarnessSession(s._id, org);
        expect(row!.session).to.include({ status: 'Failed', lastActivityAt: 77, failReason: 'why' });
        expect((await repo.findDetail(CHAT, s._id, org, { liveOnly: true }))!.failedRunBy).to.equal(asker);
        expect(row!.session.modelInfo).to.include({ modelName: 'm1' });
        // The entry's asker is stored on both stores; PostgreSQL's read of an entry does not return it yet (a reader of
        // entries, not this write, would need it).
        expect((row!.session.conversationErrors ?? []).map((e) => e.message)).to.deep.equal(['why']);

        const none = await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [], { scope: { actorId: user, collaborator: false }, ledgerAfter: stepLedger, state: { status: 'Complete', failReason: null } }, tx), { org });
        expect(none).to.deep.equal([]);
        const after = (await repo.findHarnessSession(s._id, org))!;
        expect(after.session.status).to.equal('Complete');
        expect(after.session.failReason ?? null).to.equal(null);
        expect(await contents(org, s._id)).to.deep.equal([[1, 'failed']]);
      });

      it(`keeps the newest ${String(MAX_CONVERSATION_ERRORS)} errors`, async () => {
        const org = fx.newId(), user = fx.newId();
        const s = await durable(org, user);
        for (let i = 1; i <= MAX_CONVERSATION_ERRORS + 2; i++) {
          await uow.run((tx) => repo.appendDurableRows({ sessionId: s._id, orgId: org }, [], { scope: { actorId: user, collaborator: false }, ledgerAfter: stepLedger, state: { appendError: { message: `e${String(i)}` } } }, tx), { org });
        }
        const errors = (await repo.findHarnessSession(s._id, org))!.session.conversationErrors ?? [];
        expect(errors).to.have.length(MAX_CONVERSATION_ERRORS);
        expect([errors[0]!.message, errors.at(-1)!.message]).to.deep.equal(['e3', `e${String(MAX_CONVERSATION_ERRORS + 2)}`]);
      });
    });

    it('retention lists idle live sessions oldest first and expires one only while it is still idle', async () => {
      const org = fx.newId(), user = fx.newId();
      const old = await open(org, user, { lastActivityAt: 10 });
      const older = await open(org, user, { lastActivityAt: 5 });
      await open(org, user, { lastActivityAt: 1_000 });
      expect(await repo.listIdleSessions(org, 100, 10)).to.deep.equal([older._id, old._id]);
      expect(await repo.listIdleSessions(org, 100, 1)).to.deep.equal([older._id]);
      expect(await repo.expireIdleSession(org, old._id, 100, 4242)).to.equal(true);
      expect(await repo.expireIdleSession(org, old._id, 100, 4243)).to.equal(false);
      expect(await repo.expireIdleSession(org, older._id, 3, 4243)).to.equal(false);
      expect(await repo.listIdleSessions(org, 100, 10)).to.deep.equal([older._id]);
      const row = await repo.findHarnessSession(old._id, org);
      expect(row!.session.isDeleted).to.equal(true);
      expect(row!.erasureRequestedAt).to.equal(4242);
    });

    it('lists erasure requests of every org by (requestedAt, id) and pages on that cursor', async () => {
      const orgA = fx.newId(), orgB = fx.newId(), user = fx.newId();
      const base = 9_000_000_000_000 + Math.floor(Math.random() * 1_000_000) * 10;
      const a = await open(orgA, user, { lastActivityAt: 1 });
      const b = await open(orgB, user, { lastActivityAt: 1 });
      const live = await open(orgA, user, { lastActivityAt: 1 });
      await repo.softDelete(a._id, actor(orgA, user));
      await repo.setHarnessFields(a._id, orgA, { erasureRequestedAt: base + 1 });
      await repo.expireIdleSession(orgB, b._id, 2, base + 2);
      await repo.setHarnessFields(live._id, orgA, { erasureRequestedAt: base + 1 });
      const ours = (rows: Awaited<ReturnType<typeof repo.listErasureRequests>>) =>
        rows.filter((r) => [a._id, b._id, live._id].includes(r.sessionId));
      const first = ours(await repo.listErasureRequests({ requestedAt: base, sessionId: '0'.repeat(24) }, 1000));
      expect(first.map((r) => [r.orgId, r.sessionId, r.requestedAt])).to.deep.equal([
        [orgA, a._id, base + 1],
        [orgB, b._id, base + 2],
      ]);
      expect(first[0]!.deletedBy).to.equal(user);
      expect(first[1]).to.not.have.property('deletedBy');
      const next = ours(await repo.listErasureRequests({ requestedAt: base + 1, sessionId: a._id }, 1000));
      expect(next.map((r) => r.sessionId)).to.deep.equal([b._id]);
    });

    it('the backfill reads deleted sessions with their message and citation counts, per org or for every org', async () => {
      const org = fx.newId(), user = fx.newId();
      const gone = await open(org, user);
      await repo.appendMessages(gone._id, org, [botMsg('x', { citations: [{ citationId: fx.newId() }, { citationId: fx.newId() }] }), botMsg('y')]);
      await repo.softDelete(gone._id, actor(org, user));
      const kept = await open(org, user);
      const listed = await repo.listDeletedSessions(null, 10, org);
      expect(listed.map((r) => r.sessionId)).to.deep.equal([gone._id]);
      expect(listed[0]).to.deep.include({ orgId: org, isDeleted: true, deletedBy: user, messages: 3, citations: 2 });
      expect(listed[0]!.updatedAt).to.be.instanceOf(Date);
      expect(await repo.listDeletedSessions(gone._id, 10, org)).to.deep.equal([]);
      const everyOrg = await repo.listDeletedSessions(null, 100_000, null);
      expect(everyOrg.map((r) => r.sessionId)).to.include(gone._id);
      const states = await repo.sessionDeletionStates(org, [kept._id, gone._id, 'bad']);
      expect(states.map((r) => [r.sessionId, r.isDeleted, r.messages])).to.deep.equal(
        [[gone._id, true, 3], [kept._id, false, 1]].sort((x, y) => String(x[0]).localeCompare(String(y[0]))),
      );
      expect(await repo.sessionDeletionStates(fx.newId(), [gone._id])).to.deep.equal([]);
    });

    it("lists a person's own undeleted sessions by id, chats and agent chats", async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const chat = await open(org, user, { title: 'c' });
      const agentChat = await open(org, user, { title: 'a', sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' });
      const gone = await open(org, user);
      await repo.softDelete(gone._id, actor(org, user));
      await open(org, other);
      const rows = await repo.listUserSessionsAfter(org, user, null, 10);
      expect(rows.map((r) => [r._id, r.sessionType, r.title])).to.deep.equal([
        [chat._id, 'chat', 'c'],
        [agentChat._id, 'agent', 'a'],
      ]);
      expect(rows[1]!.agentKey).to.equal('ag');
      expect((await repo.listUserSessionsAfter(org, user, chat._id, 10)).map((r) => r._id)).to.deep.equal([agentChat._id]);
      expect(await repo.listUserSessionsAfter(org, user, null, 1)).to.have.length(1);
    });

    it('erasure removes a session with its messages and its citations, counting each', async () => {
      const org = fx.newId(), user = fx.newId();
      const [c1, c2] = await repo.createCitations([
        { content: 'a', chunkIndex: 0, citationType: 't', metadata: { orgId: org, recordId: 'r1', mimeType: 'm', recordName: 'n', origin: 'o' } },
        { content: 'b', chunkIndex: 1, citationType: 't', metadata: { orgId: org, recordId: 'r2', mimeType: 'm', recordName: 'n', origin: 'o' } },
      ]);
      const s = await open(org, user);
      await repo.appendMessages(s._id, org, [botMsg('x')]);
      expect(await repo.deleteCitations([c1!._id, c2!._id], fx.newId())).to.equal(0);
      expect(await repo.deleteCitations([c1!._id, c2!._id, 'bad'], org)).to.equal(2);
      expect(await repo.getCitations([c1!._id], org)).to.deep.equal([]);
      expect(await repo.discardSession(s._id, fx.newId())).to.deep.equal({ sessions: 0, messages: 0 });
      expect(await repo.discardSession(s._id, org)).to.deep.equal({ sessions: 1, messages: 2 });
      expect(await repo.findHarnessSession(s._id, org)).to.equal(null);
    });

    it("marks an erased upload removed in the org's other conversations, and finds who carries an upload", async () => {
      const org = fx.newId(), user = fx.newId();
      const att = (recordId: string) => ({ ...userMsg('with file'), attachments: [{ recordId, recordName: 'f' }, { recordId: 'keep', recordName: 'k' }] }) as NewMessage;
      const erased = await open(org, user, {}, att('up-1'));
      const other = await open(org, user, {}, att('up-1'));
      const unrelated = await open(org, user, {}, att('up-2'));
      const carriers = await repo.findAttachmentCarriers(org, ['up-1', 'up-2', 'none']);
      expect([...carriers.keys()].sort()).to.deep.equal(['up-1', 'up-2']);
      expect([erased._id, other._id]).to.include(carriers.get('up-1'));
      expect(carriers.get('up-2')).to.equal(unrelated._id);
      expect((await repo.findAttachmentCarriers(fx.newId(), ['up-1'])).size).to.equal(0);
      expect(await repo.markAttachmentsRemoved(org, erased._id, ['up-1'])).to.equal(1);
      expect(await repo.markAttachmentsRemoved(org, erased._id, ['up-1'])).to.equal(0);
      const [marked] = (await repo.listMessages(other._id, { orgId: org })).map((r) => r.dto);
      expect(marked!.attachments).to.deep.equal([{ recordId: 'up-1', recordName: 'f', removed: true }, { recordId: 'keep', recordName: 'k' }]);
      const [own] = (await repo.listMessages(erased._id, { orgId: org })).map((r) => r.dto);
      expect(own!.attachments![0]).to.not.have.property('removed');
      // a removed upload is still carried: that message names it
      expect((await repo.findAttachmentCarriers(org, ['up-1'])).has('up-1')).to.equal(true);
    });

    it("an answer stored before its list told of a connector's calls is kept from others by its steps, and stays its asker's", async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      const did = (toolName: string) =>
        ({ parts: [{ type: 'tool_call', toolCallId: 't1', toolName, status: 'completed' }, { type: 'text', content: 'ok', isFinal: true }] }) as Partial<NewMessage>;
      const NONE = { recordIds: [], complete: true };
      await repo.appendMessages(s._id, org, [
        botMsg('no list', did('mcp_tracker__list')),
        botMsg('an empty list from before calls were counted', { ...did('mcp_tracker__list'), sourcesRead: NONE } as Partial<NewMessage>),
        botMsg('a search', { ...did('knowledgegraph__search'), sourcesRead: NONE } as Partial<NewMessage>),
      ]);
      const answers = async (reader: string) => {
        const rows = (await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto as unknown as ViewerMessage).filter((m) => m.messageType === 'bot_response');
        const shown = await redactMessagesFor(undefined as never, viewerOf(reader, org), rows, () => user, { known: newReadable(), whole: true });
        return shown.map((m) => (m as { answerHidden?: unknown }).answerHidden);
      };
      setConversationRepository(repo);
      try {
        const unnamed = { redacted: true, reason: 'sources_not_known' };
        expect(await answers(fx.newId())).to.deep.equal([unnamed, unnamed, undefined]);
        expect(await answers(user)).to.deep.equal([undefined, undefined, undefined]);
      } finally {
        setConversationRepository();
      }
    });

    it("finds an owner's live chats that hold a file: attached, cited as a chat file, or the chat it was made in", async () => {
      const org = fx.newId(), user = fx.newId(), someone = fx.newId();
      const att = (recordId: string, authorUserId = user) => ({ ...userMsg('with file'), authorUserId, attachments: [{ recordId, recordName: 'f' }] }) as NewMessage;
      const cite = async (recordId: string, connector: string, orgId = org) =>
        (await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: { orgId, recordId, connector, mimeType: 'm', recordName: 'n', origin: 'UPLOAD' } }]))[0]!;
      const cites = (c: { _id: string }) => botMsg('see', { citations: [{ citationId: c._id }] } as Partial<NewMessage>);
      const attached = await open(org, user, {}, att('up-1'));
      const again = await open(org, user, {}, att('up-1'));
      // A copy of a chat keeps the citation, not the attachment.
      const copy = await open(org, user);
      await repo.appendMessages(copy._id, org, [cites(await cite('up-1', 'ATTACHMENTS'))]);
      // A citation of a knowledge record is not a chat file's.
      const knowledge = await open(org, user);
      await repo.appendMessages(knowledge._id, org, [cites(await cite('up-1', 'KB'))]);
      const made = await open(org, user);
      const agents = await open(org, user, { sessionType: 'agent', agentKey: 'agent-1' } as Partial<NewSession>, att('up-2'));
      const deleted = await open(org, user, {}, att('up-1'));
      await repo.softDelete(deleted._id, actor(org, user));
      const foreign = await open(org, someone, {}, att('up-1', someone));
      const elsewhere = fx.newId();
      const otherOrg = await open(elsewhere, user, {}, att('up-1'));
      const ask = async (orgId: string, owner: string, recordIds: string[], sessionIds: string[] = []) =>
        (await repo.listOwnedChatsHolding(orgId, [
          ...recordIds.map((recordId) => ({ recordId, ownerId: owner })),
          ...sessionIds.map((conversationId, i) => ({ recordId: `made-${i}`, ownerId: owner, conversationId })),
        ]))
          .map((c) => ({ ...c, recordIds: [...c.recordIds].sort() }))
          .sort((x, y) => x.sessionId.localeCompare(y.sessionId));
      const held = (...rows: Array<[{ _id: string }, string[], string?]>) =>
        rows
          .map(([s, recordIds, agentKey]) => ({
            sessionId: s._id,
            ...(agentKey && { agentKey }),
            recordIds,
            attached: s === copy || s === made ? [] : recordIds,
          }))
          .sort((x, y) => x.sessionId.localeCompare(y.sessionId));

      expect(await ask(org, user, ['up-1', 'up-2', 'none'], [made._id, deleted._id, foreign._id, otherOrg._id])).to.deep.equal(
        held([attached, ['up-1']], [again, ['up-1']], [copy, ['up-1']], [made, ['made-0']], [agents, ['up-2'], 'agent-1']),
      );
      expect(await ask(org, someone, ['up-1'])).to.deep.equal(held([foreign, ['up-1']]));
      expect(await ask(elsewhere, user, ['up-1'], [attached._id])).to.deep.equal(held([otherOrg, ['up-1']]));
      expect(await ask(fx.newId(), user, ['up-1'], [attached._id])).to.deep.equal([]);
      expect(await ask(org, fx.newId(), ['up-1'], [attached._id])).to.deep.equal([]);
      expect(await ask(org, user, [], [])).to.deep.equal([]);
      expect(await ask(org, user, ['none'], ['not-an-id'])).to.deep.equal([]);
    });

    describe('a message carries the file it shows, unless someone else is noted to have put it there', () => {
      const naming = (recordId: string, over: Record<string, unknown> = {}) =>
        ({ ...userMsg('with file'), attachments: [{ recordId, recordName: 'f' }], ...over }) as NewMessage;
      /** Whether the org's messages carry one of Ann's files. */
      const world = () => {
        const org = fx.newId(), ann = fx.newId(), bob = fx.newId();
        const carries = async (recordId: string, ownerId: string | null = ann, orgId = org): Promise<boolean> => {
          const ownerOf = new Map(ownerId === null ? [] : [[recordId, ownerId]]);
          const carrier = (await repo.findAttachmentCarriers(orgId, [recordId], ownerOf)).has(recordId);
          expect((await repo.listCarriedAttachments(orgId, [recordId], undefined, { ownerOf })).includes(recordId)).to.equal(carrier);
          return carrier;
        };
        return { org, ann, bob, carries };
      };

      it('counts what the owner sent, and not a file noted as put there by someone else', async () => {
        const { org, ann, bob, carries } = world();
        const own = await open(org, ann, {}, naming('ann-1'));
        const noted = (recordId: string, over = {}) => naming(recordId, { filesPutBy: [{ recordId, userId: bob }], ...over });
        const theirs = await open(org, bob, {}, noted('ann-1'));
        await repo.appendMessages(theirs._id, org, [noted('ann-2')]);
        await repo.appendMessages(own._id, org, [noted('ann-3', { senderId: bob })]);
        expect(await carries('ann-1')).to.equal(true);
        for (const id of ['ann-2', 'ann-3']) {
          expect(await carries(id), id).to.equal(false);
          // Whose it is not said: any message counts.
          expect(await carries(id, null), id).to.equal(true);
        }
        // That she writes there herself changes nothing: she did not put the file there, and it opens for no one by this row.
        await repo.appendMessages(theirs._id, org, [{ ...userMsg('hello'), senderId: ann } as NewMessage]);
        expect(await carries('ann-2')).to.equal(false);
        // The chat being deleted is left out, and what someone else put there keeps nothing.
        const elsewhere = { liveOnly: true, ownerOf: new Map([['ann-1', ann]]) };
        expect(await repo.listCarriedAttachments(org, ['ann-1'], own._id, elsewhere)).to.deep.equal([]);
        expect(await repo.listCarriedAttachments(org, ['ann-1'], theirs._id, elsewhere)).to.deep.equal(['ann-1']);
      });

      it('an older row, which can name the wrong person or no one, keeps the file it shows', async () => {
        const { org, ann, bob, carries } = world();
        const rows = [
          ['names no one, in a chat that changed hands before that was recorded', naming('ann-1')],
          ['asked again by the next owner', naming('ann-2', { requestedBy: bob })],
          ['written by someone else, the file added by an edit', naming('ann-3', { authorUserId: bob })],
          ['the same, from someone it was shared with', naming('ann-4', { senderId: bob })],
          ['a name filled in later', naming('ann-5', { filesPutBy: [{ recordId: 'ann-5', userId: bob, assumed: true }] })],
          ['a note about another file only', naming('ann-6', { senderId: bob, filesPutBy: [{ recordId: 'bob-1', userId: bob }] })],
        ] as const;
        // Nothing else of Ann's is in the chat, and it says nothing of her.
        const chat = await open(org, bob);
        await repo.appendMessages(chat._id, org, rows.map(([, row]) => row));
        for (const [what, row] of rows) expect(await carries(row.attachments![0]!.recordId), what).to.equal(true);
        await repo.softDelete(chat._id, actor(org, bob));
        const ownerOf = new Map([['ann-1', ann]]);
        expect(await repo.listCarriedAttachments(org, ['ann-1'], undefined, { liveOnly: true, ownerOf }), 'a deleted chat').to.deep.equal([]);
      });

      it("another organization's upload is carried by its own organization's messages alone", async () => {
        const { org, ann, bob, carries } = world();
        const elsewhere = fx.newId();
        await open(org, bob, {}, naming('far-1', { filesPutBy: [{ recordId: 'far-1', userId: bob }] }));
        expect(await carries('far-1', ann, elsewhere)).to.equal(false);
        await open(elsewhere, ann, {}, naming('far-1'));
        expect(await carries('far-1', ann, elsewhere)).to.equal(true);
        expect(await carries('far-1', ann)).to.equal(false);
      });

      it('a chat handed over still carries what its earlier owner put there', async () => {
        const { org, ann, bob, carries } = world();
        const chat = await open(org, ann, {}, naming('ann-1'));
        await repo.transferOwners(org, [chat._id], ann, bob);
        await repo.appendMessages(chat._id, org, [naming('ann-2', { filesPutBy: [{ recordId: 'ann-2', userId: bob }] })]);
        expect(await carries('ann-1')).to.equal(true);
        expect(await carries('ann-2'), 'put there by the next owner').to.equal(false);
      });

      it('asked again and again by someone else, only a name noted when the file was put there says it is not the owner\'s', async () => {
        const { org, ann, bob, carries } = world();
        const file = (recordId: string) => ({ recordId, recordName: 'f' });
        const chat = await open(org, ann, {}, userMsg('hello'));
        let [question] = await repo.appendMessages(chat._id, org, [
          naming('ann-1', {
            senderId: bob,
            attachments: ['ann-1', 'ann-2'].map(file),
            filesPutBy: [{ recordId: 'ann-2', userId: bob }],
          }),
        ]);
        const stillSo = async (when: string) => {
          expect(await carries('ann-1'), `no name noted, ${when}`).to.equal(true);
          expect(await carries('ann-2'), `noted as someone else's, ${when}`).to.equal(false);
        };
        await stillSo('as first stored');
        for (const when of ['asked again', 'asked again twice']) {
          const filesPutBy = await repo.whoPutQuestionFiles(org, chat._id, question!._id);
          expect(filesPutBy, when).to.deep.equal([
            { recordId: 'ann-1', userId: bob, assumed: true },
            { recordId: 'ann-2', userId: bob },
          ]);
          await repo.deleteMessages([question!._id], org, undefined, chat._id);
          [question] = await repo.appendMessages(chat._id, org, [
            naming('ann-1', { senderId: bob, attachments: ['ann-1', 'ann-2'].map(file), filesPutBy }),
          ]);
          await stillSo(when);
        }
        // An edit that leaves the files where they are changes nothing of it.
        await repo.updateUserQueryContent(question!._id, org, chat._id, 'edited', { attachments: ['ann-1', 'ann-2'].map(file), putBy: bob });
        await stillSo('edited');
        // Another chat of hers that holds both goes.
        const other = await open(org, ann, {}, naming('ann-1', { attachments: ['ann-1', 'ann-2'].map(file) }));
        expect(await carries('ann-2'), 'while her other chat holds it').to.equal(true);
        await repo.deleteMessages((await repo.listMessages(other._id, { orgId: org })).map((m) => m.dto._id), org, undefined, other._id);
        await stillSo('her other chat gone');
        // What a file opens for is by the name alone, assumed or noted.
        const holding = await repo.listOwnedChatsHolding(org, [{ recordId: 'ann-1', ownerId: ann }]);
        expect(holding).to.deep.equal([]);
      });

      it('a copy carries every file it shows, and not what someone else put below the copied messages', async () => {
        const { org, bob, carries } = world();
        const noted = (recordId: string, over = {}) => naming(recordId, { filesPutBy: [{ recordId, userId: bob }], ...over });
        const fork = await open(
          org, bob, { metadata: { forkedFromConversationId: fx.newId(), forkedMessageCount: 1 } } as Partial<NewSession>, noted('ann-1'),
        );
        await repo.appendMessages(fork._id, org, [noted('ann-2'), noted('ann-3', { copied: true })]);
        expect(await carries('ann-1')).to.equal(true);
        expect(await carries('ann-2')).to.equal(false);
        expect(await carries('ann-3')).to.equal(true);
        // How many were copied is not said: all of them may be.
        await open(org, bob, { metadata: { forkedFromConversationId: fx.newId() } } as Partial<NewSession>, noted('ann-4'));
        expect(await carries('ann-4')).to.equal(true);
      });
    });

    it('an archive of the owner a chat leaves is the next owner\'s, and one someone else made stays theirs', async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), eve = fx.newId();
      const own = await open(org, bob), others = await open(org, bob), live = await open(org, bob);
      await repo.setArchived(CHAT, own._id, org, { by: bob });
      await repo.setArchived(CHAT, others._id, org, { by: eve });
      expect(await repo.transferOwners(org, [own._id, others._id, live._id], bob, ann)).to.have.members([own._id, others._id, live._id]);
      expect(await repo.findById(own._id)).to.include({ userId: ann, initiator: ann, isArchived: true, archivedBy: ann });
      expect((await repo.findById(others._id))!.archivedBy).to.equal(eve);
      expect((await repo.findById(live._id))!.archivedBy ?? null).to.equal(null);
    });

    it('a chat handed over keeps the files its earlier owners put in it, and opens none it names later', async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), eve = fx.newId();
      const att = (recordId: string, over: Record<string, unknown> = {}) =>
        ({ ...userMsg('with file'), attachments: [{ recordId, recordName: 'f' }], ...over }) as NewMessage;
      const citing = async (recordId: string) => {
        const [c] = await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: { orgId: org, recordId, connector: 'ATTACHMENTS', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' } }]);
        return botMsg('see', { citations: [{ citationId: c!._id }] } as Partial<NewMessage>);
      };
      const chat = await open(org, bob, {}, att('bob-1'));
      await repo.appendMessages(chat._id, org, [await citing('bob-2')]);
      const holds = async (ownerId: string, recordId: string, conversationId?: string, orgId = org): Promise<boolean> => {
        const chats = await repo.listOwnedChatsHolding(orgId, [{ recordId, ownerId, ...(conversationId && { conversationId }) }]);
        return chats.some((c) => c.sessionId === chat._id && c.recordIds.includes(recordId));
      };

      expect(await repo.transferOwners(org, [chat._id], bob, ann)).to.deep.equal([chat._id]);
      // Ann's own messages: a file of hers, and ids of Bob's files that were never in the chat.
      await repo.appendMessages(chat._id, org, [att('ann-1'), att('bob-3'), await citing('bob-4')]);
      for (const again of [false, true]) {
        if (again) expect(await repo.transferOwners(org, [chat._id], ann, eve)).to.deep.equal([chat._id]);
        expect(await holds(bob, 'bob-1'), 'attached').to.equal(true);
        expect(await holds(bob, 'bob-2'), 'cited').to.equal(true);
        expect(await holds(bob, 'made', chat._id), 'made in it').to.equal(true);
        expect(await holds(ann, 'ann-1'), "the next owner's").to.equal(true);
        expect(await holds(bob, 'bob-3'), 'attached by someone else').to.equal(false);
        expect(await holds(bob, 'bob-4'), "cited in someone else's chat").to.equal(false);
        expect(await holds(ann, 'bob-1'), "not the next owner's").to.equal(false);
        expect(await holds(fx.newId(), 'made', chat._id), 'made by a stranger').to.equal(false);
        expect(await holds(bob, 'bob-1', undefined, fx.newId()), 'another org').to.equal(false);
      }
      // A message that names its sender speaks for them.
      await repo.appendMessages(chat._id, org, [att('bob-5', { authorUserId: bob }), att('bob-6', { authorUserId: ann })]);
      expect(await holds(bob, 'bob-5')).to.equal(true);
      expect(await holds(bob, 'bob-6')).to.equal(false);
      await repo.softDelete(chat._id, actor(org, eve));
      expect(await holds(bob, 'bob-1'), 'deleted').to.equal(false);
    });

    it("a hand-over filled in later says whose a row is, and gives nobody a file; one without the mark does as ever", async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), eve = fx.newId();
      const file = (recordId: string) => ({ ...userMsg('with file'), attachments: [{ recordId, recordName: 'f' }] }) as NewMessage;
      const taken = (mark: Record<string, unknown>) =>
        open(org, ann, { metadata: { handedOver: [{ from: bob, seq: 1, ...mark }] } }, file('bob-1'));
      const holds = async (chat: { _id: string }, ownerId: string, recordId: string, conversationId?: string) =>
        (await repo.listOwnedChatsHolding(org, [{ recordId, ownerId, ...(conversationId && { conversationId }) }])).some((c) => c.sessionId === chat._id);
      const detail = async (chat: { _id: string }) => (await repo.findDetail(CHAT, chat._id, org))!;
      const writerOfFirst = async (chat: { _id: string }) =>
        String(((await repo.listMessages(chat._id, { orgId: org }))[0]!.dto as unknown as Record<string, unknown>).requestedBy);

      const kept = await taken({});
      expect(await holds(kept, bob, 'bob-1')).to.equal(true);
      expect(await holds(kept, bob, 'made', kept._id)).to.equal(true);
      expect(earlierFileOwnersOf(await detail(kept))).to.deep.equal([bob]);
      // Whatever the mark says, it is one.
      for (const filled of [true, false, null, 'later']) {
        const chat = await taken({ filled });
        expect(await holds(chat, bob, 'bob-1'), 'attached').to.equal(false);
        expect(await holds(chat, bob, 'made', chat._id), 'made in it').to.equal(false);
        expect(earlierFileOwnersOf(await detail(chat))).to.deep.equal([]);
        expect(earlierOwnersOf(await detail(chat))).to.deep.equal([bob]);
        expect(await writerOfFirst(chat), "the row is still Bob's").to.equal(bob);
        // Handed over once more: the new hand-over gives the files of its own owner, never Bob's.
        await repo.appendMessages(chat._id, org, [file('ann-1')]);
        expect(await repo.transferOwners(org, [chat._id], ann, eve)).to.deep.equal([chat._id]);
        expect(await holds(chat, ann, 'ann-1')).to.equal(true);
        expect(await holds(chat, bob, 'bob-1')).to.equal(false);
        expect(earlierFileOwnersOf(await detail(chat))).to.deep.equal([ann]);
        expect(earlierOwnersOf(await detail(chat))).to.deep.equal([bob, ann]);
      }
    });

    it('a chat taken over says whose it was, beside what is read, and is listed for them while it lives', async () => {
      const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), eve = fx.newId();
      const [first, second, own] = [await open(org, bob), await open(org, bob), await open(org, bob)];
      const detail = async (id: string) => (await repo.findDetail(CHAT, id, org))!;
      await repo.transferOwners(org, [first._id, second._id], bob, ann);
      await repo.transferOwners(org, [second._id], ann, eve);
      expect(earlierOwnersOf(await detail(first._id))).to.deep.equal([bob]);
      expect(earlierOwnersOf(await detail(second._id))).to.deep.equal([bob, ann]);
      expect(earlierOwnersOf(await detail(own._id))).to.deep.equal([]);
      expect(JSON.stringify(await detail(first._id))).to.not.include(bob);

      expect(await repo.listTakenFrom(org, bob, 10)).to.deep.equal([first._id, second._id].sort());
      expect(await repo.listTakenFrom(org, bob, 1)).to.have.length(1);
      expect(await repo.listTakenFrom(org, ann, 10)).to.deep.equal([second._id]);
      expect(await repo.listTakenFrom(org, eve, 10)).to.deep.equal([]);
      expect(await repo.listTakenFrom(fx.newId(), bob, 10), 'another org').to.deep.equal([]);
      expect(await repo.listTakenFrom(org, 'not-an-id', 10)).to.deep.equal([]);
      await repo.softDelete(first._id, actor(org, ann));
      expect(await repo.listTakenFrom(org, bob, 10), 'deleted').to.deep.equal([second._id]);
      // Back with the person: it is no one else's.
      await repo.transferOwners(org, [second._id], eve, bob);
      expect(await repo.listTakenFrom(org, bob, 10)).to.deep.equal([]);
    });

    describe("a row that names no one is its chat's owner's of its time", () => {
      const turn = (word: string, over: Partial<NewMessage> = {}): NewMessage[] => [
        { ...userMsg(`${word} asked`), ...over },
        botMsg(`${word} answered ::artifact[${word}](x)`, { runId: `run-${word}`, ...over } as Partial<NewMessage>),
      ];
      const world = async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), carl = fx.newId();
        const [question, answer] = turn('bobs');
        const chat = await open(org, bob, {}, question);
        await repo.appendMessages(chat._id, org, [answer!]);
        expect(await repo.transferOwners(org, [chat._id], bob, ann)).to.deep.equal([chat._id]);
        await repo.appendMessages(chat._id, org, [...turn('anns'), ...turn('carls', { senderId: carl })]);
        const rows = async (over: Record<string, unknown> = {}) => (await repo.listMessages(chat._id, { orgId: org, ...over })).map((r) => r.dto);
        return { org, bob, ann, carl, chat, rows };
      };
      const names = (row: object) => {
        const { requestedBy, authorUserId, senderId } = row as Record<string, unknown>;
        return { ...(requestedBy != null && { requestedBy }), ...(authorUserId != null && { authorUserId }), ...(senderId != null && { senderId }) };
      };

      it('every read of rows names the owner of that time, and no one on the rows since', async () => {
        const { org, bob, carl, chat, rows } = await world();
        const read = await rows();
        const expected = [{ requestedBy: bob, authorUserId: bob }, { requestedBy: bob }, {}, {}];
        expect(read.map(names)).to.deep.equal([
          ...expected,
          { requestedBy: carl, authorUserId: carl, senderId: carl },
          { requestedBy: carl, senderId: carl },
        ]);
        expect((await repo.listMessagesOfSessions([chat._id], { orgId: org })).get(chat._id)!.map((r) => names(r.dto))).to.deep.equal(read.map(names));
        const labels = await repo.listMessageLabels(org, read.map((m) => m._id));
        for (const row of read) {
          expect(names((await repo.findMessage(chat._id, org, row._id))!)).to.deep.equal(names(row));
          expect(names(labels.get(row._id)!), 'as the reader check reads it').to.deep.equal(names(row));
        }
        const [byRun] = await repo.listMessagesOfRuns(org, [chat._id], ['run-bobs']);
        expect(names(byRun!)).to.deep.equal({ requestedBy: bob });
        // What a write gives back is read the same way.
        const rated = await repo.appendFeedback(read[1]!._id, org, { isHelpful: true, timestamp: 1 });
        expect(names(rated!)).to.deep.equal({ requestedBy: bob });
      });

      describe('a failed run or a question card that names no one', () => {
        const NOBODY = '0'.repeat(24);
        const failedRun = (over: Partial<NewMessage> = {}): NewMessage => ({ ...botMsg('it failed'), messageType: 'error', ...over }) as NewMessage;
        const card = (over: Partial<NewMessage> = {}): NewMessage => ({ ...botMsg('which one'), messageType: 'tool_call', ...over }) as NewMessage;
        /** Who asked for the last failed run and card, by every read of the chat. */
        const askedBy = async (org: string, chat: string): Promise<string | null> => {
          const rows = (await repo.listMessages(chat, { orgId: org })).map((r) => r.dto);
          const last = rows.filter((m) => m.messageType === 'error' || m.messageType === 'tool_call').slice(-2);
          expect(last).to.have.length(2);
          const labels = await repo.listMessageLabels(org, last.map((m) => m._id));
          const listed = (await repo.listMessagesOfSessions([chat], { orgId: org })).get(chat)!.map((r) => r.dto);
          // A page that starts after the question.
          const page = (await repo.listMessages(chat, { orgId: org, afterSeq: last[0]!.seq - 1 })).map((r) => r.dto);
          const all = [
            ...last,
            ...last.map((m) => labels.get(m._id)!),
            ...[...listed, ...page].filter((m) => last.some((l) => l._id === m._id)),
            ...(await Promise.all(last.map(async (m) => (await repo.findMessage(chat, org, m._id))!))),
          ].map((m) => (names(m) as { requestedBy?: string }).requestedBy ?? null);
          expect(new Set(all).size, JSON.stringify(all)).to.equal(1);
          return all[0]!;
        };

        it("is whoever's its turn's question is", async () => {
          for (const by of ['senderId', 'authorUserId'] as const) {
            const org = fx.newId(), bob = fx.newId(), carl = fx.newId();
            const chat = await open(org, bob);
            await repo.appendMessages(chat._id, org, [{ ...userMsg('q'), [by]: carl }, failedRun(), card()]);
            expect(await askedBy(org, chat._id), by).to.equal(carl);
            const sent = (await repo.listMessages(chat._id, { orgId: org, withSenders: true })).slice(-2).map((r) => r.dto.senderId);
            expect(sent, by).to.deep.equal([carl, carl]);
            // The next question is the next turn's.
            await repo.appendMessages(chat._id, org, [{ ...userMsg('q'), [by]: bob }, card(), failedRun()]);
            expect(await askedBy(org, chat._id), by).to.equal(bob);
          }
        });

        it("is the owner's while nobody else ever wrote in the chat, and nobody's once someone did", async () => {
          for (const name of ['senderId', 'authorUserId', 'requestedBy']) {
            const org = fx.newId(), bob = fx.newId(), carl = fx.newId();
            const chat = await open(org, bob);
            await repo.appendMessages(chat._id, org, [userMsg('q'), failedRun(), card()]);
            expect(await askedBy(org, chat._id)).to.equal(null);
            await repo.appendMessages(chat._id, org, [botMsg('mine', { requestedBy: bob } as Partial<NewMessage>)]);
            expect(await askedBy(org, chat._id)).to.equal(null);
            await repo.appendMessages(chat._id, org, [botMsg('theirs', { [name]: carl } as Partial<NewMessage>), userMsg('q'), failedRun(), card()]);
            expect(await askedBy(org, chat._id), name).to.equal(NOBODY);
          }
        });

        it("a search of the owner's own words finds it only while it is theirs", async () => {
          const org = fx.newId(), bob = fx.newId(), carl = fx.newId();
          const parts: ConversationListPart[] = [{ scope: { access: { kind: 'any', owned: true, shareRows: false, projectIds: [] } }, archived: 'no' }];
          const failed = (word: string) => failedRun({ content: `${word} is not reachable` });
          const finds = async (word: string) => {
            const { sessionIds, answers } = await repo.findContentCandidates({ orgId: org, userId: bob, parts }, word, { sessions: 10, answers: 10, answersPerSession: 3 });
            expect(sessionIds).to.deep.equal([]);
            return [answers.map((a) => a.sessionId), (await repo.findIdsByContent(org, bob, word)).ids];
          };
          const chat = await open(org, bob);
          await repo.appendMessages(chat._id, org, [failed('heron')]);
          expect(await finds('heron')).to.deep.equal([[chat._id], [chat._id]]);
          await repo.appendMessages(chat._id, org, [{ ...userMsg('q'), senderId: carl } as NewMessage, failed('osprey')]);
          expect(await finds('osprey')).to.deep.equal([[], []]);
          // Someone else wrote here, so nobody can say whose the first one is; one after the owner's named question is theirs.
          expect(await finds('heron')).to.deep.equal([[], []]);
          await repo.appendMessages(chat._id, org, [{ ...userMsg('q'), senderId: bob } as NewMessage, failed('crane')]);
          expect(await finds('crane')).to.deep.equal([[chat._id], [chat._id]]);
        });

        it('with no question before it, the same', async () => {
          const org = fx.newId(), bob = fx.newId(), carl = fx.newId();
          const chat = await open(org, bob, {}, failedRun());
          await repo.appendMessages(chat._id, org, [card()]);
          expect(await askedBy(org, chat._id)).to.equal(null);
          await repo.appendMessages(chat._id, org, [{ ...userMsg('q'), senderId: carl } as NewMessage]);
          expect(await askedBy(org, chat._id)).to.equal(NOBODY);
        });

        it('one that names someone, and any other row, reads as it is', async () => {
          const org = fx.newId(), bob = fx.newId(), carl = fx.newId(), dora = fx.newId();
          const chat = await open(org, bob);
          await repo.appendMessages(chat._id, org, [
            { ...userMsg('q'), senderId: carl } as NewMessage,
            failedRun({ requestedBy: dora } as Partial<NewMessage>),
            card({ senderId: dora } as Partial<NewMessage>),
            botMsg('a'),
          ]);
          const read = (await repo.listMessages(chat._id, { orgId: org, withSenders: true })).slice(-3).map((r) => names(r.dto));
          expect(read).to.deep.equal([{ requestedBy: dora }, { senderId: dora }, {}]);
        });

        // As the reader check reads a row (`listMessageLabels`), and whose it takes it for (`rowAuthorOf`).
        const judgedAs = async (row: (carl: string) => NewMessage): Promise<{ author: unknown; carl: string; bob: string }> => {
          const org = fx.newId(), bob = fx.newId(), carl = fx.newId();
          const chat = await open(org, bob, {}, userMsg('q'));
          await repo.appendMessages(chat._id, org, [botMsg('theirs', { senderId: carl } as Partial<NewMessage>)]);
          const [stored] = await repo.appendMessages(chat._id, org, [row(carl)]);
          const labels = await repo.listMessageLabels(org, [stored!._id]);
          return { author: rowAuthorOf(labels.get(stored!._id)!, bob), carl, bob };
        };

        it('the reader check takes a failed run that names only its sender for theirs', async () => {
          const { author, carl } = await judgedAs((by) => failedRun({ senderId: by } as Partial<NewMessage>));
          expect(author).to.equal(carl);
        });

        it('the reader check takes a question card that names only its sender for theirs', async () => {
          const { author, carl } = await judgedAs((by) => card({ senderId: by } as Partial<NewMessage>));
          expect(author).to.equal(carl);
        });

        it("the reader check takes a row that is nobody's for nobody's, not for the owner's", async () => {
          const { author, bob } = await judgedAs(() => failedRun());
          expect(author).to.equal(NOBODY).and.not.equal(bob);
        });

        it("in a chat handed over it is its question's, else the owner's of that time", async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), carl = fx.newId();
          const chat = await open(org, bob);
          await repo.appendMessages(chat._id, org, [userMsg('q'), failedRun(), card()]);
          await repo.transferOwners(org, [chat._id], bob, ann);
          expect(await askedBy(org, chat._id)).to.equal(bob);
          await repo.appendMessages(chat._id, org, [userMsg('q'), failedRun(), card()]);
          expect(await askedBy(org, chat._id)).to.equal(null);
          await repo.appendMessages(chat._id, org, [{ ...userMsg('q'), senderId: carl } as NewMessage, failedRun(), card()]);
          expect(await askedBy(org, chat._id)).to.equal(carl);
        });

        it("it is nobody's once anyone but the owner of that time wrote there, before a hand-over and after it alike", async () => {
          for (const name of ['senderId', 'authorUserId', 'requestedBy']) {
            for (const when of ['before', 'after']) {
              const org = fx.newId(), bob = fx.newId(), ann = fx.newId(), carl = fx.newId();
              const chat = await open(org, bob);
              const theirs = botMsg('theirs', { [name]: carl } as Partial<NewMessage>);
              await repo.appendMessages(chat._id, org, [botMsg('mine', { [name]: bob } as Partial<NewMessage>), ...(when === 'before' ? [theirs] : []), userMsg('q'), failedRun(), card()]);
              expect(await askedBy(org, chat._id), `${name} ${when}`).to.equal(when === 'before' ? NOBODY : null);
              await repo.transferOwners(org, [chat._id], bob, ann);
              await repo.appendMessages(chat._id, org, [botMsg('new owner', { [name]: ann } as Partial<NewMessage>)]);
              expect(await askedBy(org, chat._id), `${name} ${when}`).to.equal(when === 'before' ? NOBODY : bob);
              if (when === 'after') await repo.appendMessages(chat._id, org, [theirs]);
              expect(await askedBy(org, chat._id), `${name} ${when}`).to.equal(NOBODY);
            }
          }
        });
      });

      it('a question keeps a source stored without its name and id as that', async () => {
        const { org, chat, rows } = await world();
        const kb = [{ name: 'Restricted source', redacted: true }];
        await repo.appendMessages(chat._id, org, [{ ...turn('eves')[0]!, appliedFilters: { apps: [], kb } } as unknown as NewMessage]);
        expect((await rows()).at(-1)!.appliedFilters).to.deep.equal({ apps: [], kb });
      });

      it("a turn's history names that owner as the sender too", async () => {
        const { bob, carl, rows } = await world();
        expect((await rows({ withSenders: true })).map((m) => m.senderId ?? null)).to.deep.equal([bob, bob, null, null, carl, carl]);
      });

      it('handed over again: each row is still the one\'s it was; back with its first owner, their rows name no one', async () => {
        const { org, bob, ann, chat, rows } = await world();
        const eve = fx.newId();
        await repo.transferOwners(org, [chat._id], ann, eve);
        const asked = (all: object[]) => all.slice(0, 4).map((m) => (names(m) as { requestedBy?: string }).requestedBy ?? null);
        expect(asked(await rows())).to.deep.equal([bob, bob, ann, ann]);
        await repo.transferOwners(org, [chat._id], eve, bob);
        expect(asked(await rows())).to.deep.equal([null, null, ann, ann]);
      });

      describe("a question edited is its editor's", () => {
        const kb = [{ id: 'kb-1', name: 'Handbook' }];
        const file = { recordId: 'bob-1', recordName: 'b.pdf' };
        const setup = async (over: Partial<NewMessage> = {}) => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const chat = await open(org, bob, {}, {
            ...userMsg('heron question'), attachments: [file], appliedFilters: { apps: [], kb },
            referenceData: [{ name: 'Plan', id: 'ref-1' }], ...over,
          } as unknown as NewMessage);
          const read = async () => (await repo.listMessages(chat._id, { orgId: org, withSenders: true })).map((r) => r.dto);
          const question = (await read())[0]!;
          await repo.appendMessages(chat._id, org, [botMsg('an answer')]);
          const edit = (userId: string, words: string, picks: Record<string, unknown> = {}, orgId = org) =>
            repo.updateUserQueryContent(question._id, orgId, chat._id, words, undefined, undefined, { userId, ...picks });
          const finds = async (userId: string, word: string) => (await repo.findIdsByContent(org, userId, word)).ids;
          const holds = async (ownerId: string, recordId: string) =>
            (await repo.listOwnedChatsHolding(org, [{ recordId, ownerId }])).some((c) => c.recordIds.includes(recordId));
          return { org, bob, ann, chat, question, read, edit, finds, holds };
        };

        for (const how of ['names no one', 'names its author', 'names its sender'] as const)
          it(`after a hand-over, with what they ask it with; its files stay as they were put (it ${how})`, async () => {
            const writer = fx.newId();
            const named = how !== 'names no one';
            const w = await setup(how === 'names its author' ? { authorUserId: writer } : named ? { senderId: writer, requestedBy: writer } : {});
            const bob = named ? writer : w.bob;
            await repo.transferOwners(w.org, [w.chat._id], w.bob, w.ann);
            // Who said the words, kept for the memory parts registry: the hand-over writes it, the edit takes it off.
            const partAuthor = async () => ((await w.read())[0] as { metadata?: { partAuthorId?: string } }).metadata?.partAuthorId;
            expect(await partAuthor()).to.equal(named ? undefined : bob);
            const picks = { appliedFilters: { apps: [], kb: [{ name: 'Restricted source', redacted: true }] } };
            expect(await w.edit(w.ann, 'osprey question', picks, fx.newId()), 'another org').to.equal(null);
            expect((await w.read())[0]!.content).to.equal('heron question');

            const edited = (await w.edit(w.ann, 'osprey question', picks))!;
            expect(names(edited)).to.deep.equal({ authorUserId: w.ann });
            const row = (await w.read())[0]!;
            // As the next turn's history reads it: the owner's own words, with no other sender.
            expect(row).to.include({ _id: w.question._id, seq: w.question.seq, content: 'osprey question' });
            expect(names(row)).to.deep.equal({ authorUserId: w.ann });
            expect(await partAuthor()).to.equal(undefined);
            expect(row.appliedFilters).to.deep.equal(picks.appliedFilters);
            expect((row as { referenceData?: unknown[] }).referenceData ?? []).to.deep.equal([]);
            expect(await w.finds(w.ann, 'osprey')).to.deep.equal([w.chat._id]);
            expect(await w.finds(bob, 'osprey')).to.deep.equal([]);
            expect(await repo.whoPutQuestionFiles(w.org, w.chat._id, w.question._id)).to.deep.equal([{ recordId: 'bob-1', userId: bob, assumed: true }]);
            expect(await w.holds(bob, 'bob-1')).to.equal(true);
            expect(await w.holds(w.ann, 'bob-1')).to.equal(false);
          });

        it('put back, it is whose it was, with what it was asked with', async () => {
          const w = await setup();
          await repo.transferOwners(w.org, [w.chat._id], w.bob, w.ann);
          const before = (await w.read())[0]!;
          const partAuthor = (row: object) => (row as { metadata?: { partAuthorId?: string } }).metadata?.partAuthorId;
          expect(partAuthor(before)).to.equal(w.bob);
          await repo.updateUserQueryContent(w.question._id, w.org, w.chat._id, 'osprey question', { attachments: [{ recordId: 'ann-1', recordName: 'a.pdf' }], putBy: w.ann }, undefined, { userId: w.ann });
          expect((await w.read())[0]!.appliedFilters ?? null).to.equal(null);
          expect(await repo.whoPutQuestionFiles(w.org, w.chat._id, w.question._id)).to.deep.equal([{ recordId: 'ann-1', userId: w.ann }]);
          await repo.updateUserQueryContent(w.question._id, w.org, w.chat._id, before.content, { attachments: [file], putBy: [{ recordId: 'bob-1', userId: w.bob }] }, undefined, {
            userId: w.bob, appliedFilters: before.appliedFilters, referenceData: before.referenceData, saidBy: partAuthor(before),
          });
          const after = (await w.read())[0]!;
          expect(after).to.include({ content: 'heron question', authorUserId: w.bob });
          expect(after.appliedFilters).to.deep.equal(before.appliedFilters);
          expect(after.referenceData).to.deep.equal(before.referenceData);
          expect(partAuthor(after)).to.equal(w.bob);
          expect(await w.finds(w.ann, 'heron')).to.deep.equal([]);
          expect(await w.holds(w.bob, 'bob-1')).to.equal(true);
        });

        it('its own writer edits it, or the chat was never handed over: it stays as it is but for its words', async () => {
          const never = await setup();
          await never.edit(never.ann, 'osprey question');
          const same = (await never.read())[0]!;
          expect(names(same)).to.deep.equal({});
          expect(same.appliedFilters).to.deep.equal(never.question.appliedFilters);
          expect(same.referenceData).to.deep.equal(never.question.referenceData);

          const w = await setup();
          await repo.transferOwners(w.org, [w.chat._id], w.bob, w.ann);
          const [own] = await repo.appendMessages(w.chat._id, w.org, [{ ...userMsg('egret question'), appliedFilters: { apps: [], kb } } as unknown as NewMessage]);
          const edited = (await repo.updateUserQueryContent(own!._id, w.org, w.chat._id, 'crane question', undefined, undefined, { userId: w.ann }))!;
          expect(names(edited)).to.deep.equal({});
          expect(edited.appliedFilters).to.deep.equal(own!.appliedFilters);
          expect(await w.finds(w.ann, 'crane')).to.deep.equal([w.chat._id]);
        });

        it('handed over twice: it is the last editor\'s, and stays theirs when the chat goes back', async () => {
          const w = await setup();
          const eve = fx.newId();
          await repo.transferOwners(w.org, [w.chat._id], w.bob, w.ann);
          await w.edit(w.ann, 'osprey question');
          await repo.transferOwners(w.org, [w.chat._id], w.ann, eve);
          expect(names((await w.read())[0]!)).to.deep.equal({ authorUserId: w.ann, senderId: w.ann });
          expect(await w.finds(eve, 'osprey')).to.deep.equal([]);
          await w.edit(eve, 'crane question');
          expect(names((await w.read())[0]!)).to.deep.equal({ authorUserId: eve });
          expect(await w.finds(eve, 'crane')).to.deep.equal([w.chat._id]);
          expect(await w.holds(w.bob, 'bob-1')).to.equal(true);
          await repo.transferOwners(w.org, [w.chat._id], eve, w.bob);
          expect(names((await w.read())[0]!)).to.deep.equal({ authorUserId: eve, senderId: eve });
          expect(await w.finds(w.bob, 'crane')).to.deep.equal([]);
        });
      });

      it('a row that names someone, and a chat never handed over, read as they are', async () => {
        const { org, bob, ann, chat } = await world();
        const [named] = await repo.appendMessages(chat._id, org, [botMsg('named', { requestedBy: bob } as Partial<NewMessage>)]);
        await repo.transferOwners(org, [chat._id], ann, fx.newId());
        expect(names((await repo.findMessage(chat._id, org, named!._id))!)).to.deep.equal({ requestedBy: bob });
        const own = await open(org, bob);
        expect(names((await repo.listMessages(own._id, { orgId: org, withSenders: true }))[0]!.dto)).to.deep.equal({});
      });

      it("a content search finds the owner's own words and answers, and none of an earlier owner's", async () => {
        const { org, ann, chat, rows } = await world();
        const part: ConversationListPart = {
          scope: { access: { kind: 'any', owned: true, shareRows: false, projectIds: [] } },
          archived: 'no',
        };
        const find = (word: string) => repo.findContentCandidates({ orgId: org, userId: ann, parts: [part] }, word, { sessions: 10, answers: 10, answersPerSession: 3 });
        expect(await find('bobs')).to.deep.include({ sessionIds: [], answers: [] });
        expect((await find('anns')).sessionIds).to.deep.equal([chat._id]);
        // Answers are asked about only in the chats no question matched: words that only the answer holds.
        const found = await find('anns answered');
        expect(found.sessionIds).to.deep.equal([]);
        expect(found.answers.map((a) => a._id)).to.deep.equal([(await rows())[3]!._id]);
        expect((await repo.findIdsByContent(org, ann, 'bobs')).ids).to.deep.equal([]);
        expect((await repo.findIdsByContent(org, ann, 'anns')).ids).to.deep.equal([chat._id]);
        expect((await repo.findIdsByContent(org, ann, 'carls')).ids).to.deep.equal([]);
      });

      for (const archived of ['no', 'only', 'any'] as const) {
        it(`a word that only an answer holds finds the chat for whoever's answer it is, in a chat or an agent's chat (archived: ${archived})`, async () => {
          const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
          const parts: ConversationListPart[] = [
            { scope: { access: { kind: 'any', owned: true, shareRows: true, projectIds: [] } }, archived },
            { scope: { access: { kind: 'agent', owned: true, shareRows: false, projectIds: [] } }, archived },
          ];
          const find = async (userId: string, word: string) => {
            const found = await repo.findContentCandidates({ orgId: org, userId, parts }, word, { sessions: 10, answers: 10, answersPerSession: 3 });
            return { chats: found.sessionIds, answers: found.answers.map((a) => a.sessionId) };
          };
          for (const [ref, over] of [[CHAT, {}], [{ kind: 'agent', agentKey: 'helper' } as SessionScope, { sessionType: 'agent', agentKey: 'helper' }]] as const) {
            for (const named of [{}, { requestedBy: bob }] as Array<Partial<NewMessage>>) {
              const chat = await open(org, bob, over as Partial<NewSession>, userMsg('what is the code'));
              await repo.appendMessages(chat._id, org, [botMsg('it is HERON-1, worth 4711 euros', named)]);
              await repo.transferOwners(org, [chat._id], bob, ann);
              await repo.appendMessages(chat._id, org, [userMsg('and the second one'), botMsg('it is OSPREY-2')]);
              if (archived === 'only') await repo.setArchived(ref, chat._id, org, { by: ann });
              // Ann's own copy of the chat: Bob's answer names him there, as a copy keeps it.
              const copy = await open(org, ann, over as Partial<NewSession>, { ...userMsg('what is the code'), requestedBy: bob });
              await repo.appendMessages(copy._id, org, [botMsg('it is HERON-1, worth 4711 euros', { requestedBy: bob })]);
              if (archived === 'only') await repo.setArchived(ref, copy._id, org, { by: ann });
              // Whole words and numbers, and how they begin.
              for (const word of ['HERON-1', 'HERON', 'HER', '4711', '47', '4'])
                expect(await find(ann, word), word).to.deep.equal({ chats: [], answers: [] });
              expect((await find(ann, 'OSPREY-2')).answers).to.include(chat._id);
              expect(await find(bob, 'OSPREY-2')).to.deep.equal({ chats: [], answers: [] });
            }
          }
        });
      }

      it("the artifacts the owner's own answers name are those of their time", async () => {
        const { org, chat } = await world();
        const named = await repo.listArtifactMarkerContents(chat._id, org, 100);
        expect(named).to.have.length(1);
        expect(named[0]).to.include('anns');
      });

      it('an answer of an earlier time that names the present owner is theirs: its artifacts are named too', async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const chat = await open(org, bob, {}, userMsg('q'));
        await repo.appendMessages(chat._id, org, [
          botMsg('bobs ::artifact[a](u){t|1|r1|v1}', { requestedBy: bob }),
          botMsg('anns ::artifact[b](u){t|1|r2|v2}', { requestedBy: ann }),
        ]);
        await repo.transferOwners(org, [chat._id], bob, ann);
        expect(await repo.listArtifactMarkerContents(chat._id, org, 100)).to.deep.equal(['anns ::artifact[b](u){t|1|r2|v2}']);
      });

      it("why a run failed is kept for whoever's it was: the next owner reads their own failures", async () => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const chat = await open(org, bob);
        const fail = (message: string, by: string) =>
          repo.patchTurnSession(chat._id, org, { lastActivityAt: 1, status: 'Failed', failReason: message, failedRunBy: by, appendError: { message, errorType: 't', requestedBy: by } });
        const detail = async () => (await repo.findDetail(CHAT, chat._id, org))!;
        const summary = async (owner: string) => (await repo.findVisibleSummary(q(org, owner, { id: chat._id })))!;
        await fail('bobs reason', bob);
        expect((await detail()).failReason).to.equal('bobs reason');
        expect((await summary(bob)).failReason).to.equal('bobs reason');
        await repo.transferOwners(org, [chat._id], bob, ann);
        expect(JSON.stringify(await detail())).to.not.include('bobs reason');
        expect(JSON.stringify(await summary(ann))).to.not.include('bobs reason');
        expect((await repo.findById(chat._id))!.conversationErrors ?? []).to.deep.equal([]);
        expect((await summary(ann)).failReason).to.equal(undefined);
        await fail('anns reason', ann);
        expect((await summary(ann)).failReason, 'a list row says why too').to.equal('anns reason');
        expect(await summary(ann)).to.not.have.property('conversationErrors');
        expect((await detail()).failReason).to.equal('anns reason');
        expect(await summary(ann)).to.include({ failReason: 'anns reason' }).and.not.have.property('conversationErrors');
        expect((await repo.findById(chat._id))!.conversationErrors!.map((e) => e.message)).to.deep.equal(['anns reason']);
        await repo.transferOwners(org, [chat._id], ann, bob);
        expect(JSON.stringify(await detail())).to.not.include('anns reason');
        const again = await detail();
        expect([again.conversationErrors ?? [], again.failReason], 'nor their own older one as if it were the last').to.deep.equal([[], undefined]);
      });
    });

    it('why a run failed, as the page reads it: the owner gets their own reason, everyone else none', async () => {
      const org = fx.newId(), owner = fx.newId(), collaborator = fx.newId(), reader = fx.newId();
      const chat = await open(org, owner);
      const failed = { lastActivityAt: 1, status: 'Failed' };
      const seenBy = async (who: string) => {
        const stored = [(await repo.findDetail(CHAT, chat._id, org))!, (await repo.findById(chat._id))!];
        return stored.map((read) => ownersRunFailures<object>(read, who) as { failReason?: string; failedRunBy?: string; conversationErrors?: Array<{ message: string; requestedBy?: string }> });
      };
      await repo.patchTurnSession(chat._id, org, { ...failed, failReason: 'the model stopped', failedRunBy: owner, appendError: { message: 'the model stopped', errorType: 't', requestedBy: owner } });
      for (const read of await seenBy(owner)) {
        expect(read.failReason).to.equal('the model stopped');
        expect(read.conversationErrors!.map((e) => [e.message, e.requestedBy])).to.deep.equal([['the model stopped', owner]]);
      }
      for (const other of [collaborator, reader])
        for (const read of await seenBy(other)) {
          expect(read).to.not.have.any.keys('failReason', 'conversationErrors', 'failedRunBy');
          expect(JSON.stringify(read)).to.not.include('the model stopped');
        }

      // An entry that names somebody else is nobody's here, its reason with it.
      await repo.patchTurnSession(chat._id, org, { ...failed, failReason: 'theirs', failedRunBy: collaborator, appendError: { message: 'theirs', errorType: 't', requestedBy: collaborator } });
      for (const read of await seenBy(owner)) {
        expect(JSON.stringify(read)).to.not.include('theirs').and.not.include(collaborator);
        expect((read.conversationErrors ?? []).every((e) => e.requestedBy === owner)).to.equal(true);
      }
      for (const read of await seenBy(reader)) expect(JSON.stringify(read)).to.not.include('theirs').and.not.include(collaborator);
      expect((await seenBy(collaborator))[0]).to.include({ failedRunBy: collaborator }).and.not.have.any.keys('failReason', 'conversationErrors');
    });

    describe('a file on a message counts for whoever put it there', () => {
      const file = (recordId: string) => ({ recordId, recordName: 'f' });
      const att = (recordId: string, over: Partial<NewMessage> = {}): NewMessage => ({ ...userMsg('with file'), attachments: [file(recordId)], ...over });
      const world = async (first?: Partial<NewMessage>) => {
        const org = fx.newId(), bob = fx.newId(), ann = fx.newId();
        const chat = await open(org, bob, {}, att('bob-1', first));
        const question = (await repo.listMessages(chat._id, { orgId: org }))[0]!.dto;
        const holds = async (ownerId: string, recordId: string, sessionId = chat._id, orgId = org): Promise<boolean> =>
          (await repo.listOwnedChatsHolding(orgId, [{ recordId, ownerId }])).some((c) => c.sessionId === sessionId && c.recordIds.includes(recordId));
        const citing = async (recordId: string, over: Partial<NewMessage> = {}): Promise<NewMessage> => {
          const [c] = await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 't', metadata: { orgId: org, recordId, connector: 'ATTACHMENTS', mimeType: 'm', recordName: 'n', origin: 'UPLOAD' } }]);
          return botMsg('see', { citations: [{ citationId: c!._id }], ...over });
        };
        return { org, bob, ann, chat, question, holds, citing };
      };

      for (const named of [false, true])
        it(`an edit's new files are the editor's, on a question that ${named ? 'names its writer' : 'names no one'}`, async () => {
          const writer = fx.newId();
          const { org, bob: opener, ann, chat, question, holds } = await world(named ? { authorUserId: writer } : {});
          const bob = named ? writer : opener;
          await repo.transferOwners(org, [chat._id], opener, ann);
          const edit = async (ids: string[]) =>
            (await repo.updateUserQueryContent(question._id, org, chat._id, 'edited', { attachments: ids.map(file), putBy: ann }))!;
          expect(await edit(['bob-1', 'bob-2', 'ann-1'])).to.not.have.property('filesPutBy');
          expect(await holds(bob, 'bob-1'), 'was there before').to.equal(true);
          expect(await holds(bob, 'bob-2'), 'named by the editor').to.equal(false);
          expect(await holds(ann, 'ann-1'), "the editor's own").to.equal(true);
          // Again, and after new text alone: still as it was put.
          await edit(['bob-2', 'bob-1']);
          await repo.updateUserQueryContent(question._id, org, chat._id, 'text only');
          expect(await holds(bob, 'bob-1')).to.equal(true);
          expect(await holds(bob, 'bob-2')).to.equal(false);
          // Taken out and put in again by the editor: the editor's.
          await edit([]);
          await edit(['bob-1']);
          expect(await holds(bob, 'bob-1')).to.equal(false);
          expect(await holds(bob, 'bob-1', chat._id, fx.newId()), 'another org').to.equal(false);
          expect((await repo.listMessages(chat._id, { orgId: org }))[0]!.dto).to.not.have.property('filesPutBy');
        });

      it('an edit put back leaves every file as it had been put', async () => {
        const { org, bob, ann, chat, question, holds } = await world();
        const by = await repo.whoPutQuestionFiles(org, chat._id, question._id);
        expect(by).to.deep.equal([{ recordId: 'bob-1', userId: bob, assumed: true }]);
        await repo.updateUserQueryContent(question._id, org, chat._id, 'edited', { attachments: [file('ann-1')], putBy: ann });
        expect(await repo.whoPutQuestionFiles(org, chat._id, question._id)).to.deep.equal([{ recordId: 'ann-1', userId: ann }]);
        await repo.updateUserQueryContent(question._id, org, chat._id, 'hi', { attachments: [file('bob-1')], putBy: by });
        expect(await holds(bob, 'bob-1')).to.equal(true);
        expect(await holds(ann, 'bob-1')).to.equal(false);
        const other = await open(org, bob);
        expect(await repo.whoPutQuestionFiles(org, other._id, question._id), "another chat's question").to.deep.equal([]);
        expect(await repo.whoPutQuestionFiles(fx.newId(), chat._id, question._id), 'another org').to.deep.equal([]);
        expect(await repo.whoPutQuestionFiles(org, chat._id, 'not-an-id')).to.deep.equal([]);
      });

      it('a question asked again by someone else keeps whose files it carries', async () => {
        const { org, bob, ann, chat, question, holds } = await world({ attachments: [file('bob-1'), file('ann-1')] });
        await repo.transferOwners(org, [chat._id], bob, ann);
        const filesPutBy = await repo.whoPutQuestionFiles(org, chat._id, question._id);
        await repo.deleteMessages([question._id], org, undefined, chat._id);
        expect(await holds(bob, 'bob-1')).to.equal(false);
        const [again] = await repo.appendMessages(chat._id, org, [{ ...userMsg('with file'), attachments: question.attachments, filesPutBy }]);
        expect(again).to.not.have.property('filesPutBy');
        expect(await holds(bob, 'bob-1'), 'still the one who put it').to.equal(true);
        expect(await holds(ann, 'ann-1'), 'named by the earlier owner').to.equal(false);
      });

      it('a name nobody noted stays marked as assumed however often a question is asked again, edited or put back', async () => {
        const { org, bob, ann, chat, question: first, holds } = await world({ attachments: [file('bob-1')] });
        await repo.updateUserQueryContent(first._id, org, chat._id, 'edited', { attachments: ['bob-1', 'ann-1'].map(file), putBy: ann });
        const put = [
          { recordId: 'bob-1', userId: bob, assumed: true },
          { recordId: 'ann-1', userId: ann },
        ];
        let question = first;
        const putBy = () => repo.whoPutQuestionFiles(org, chat._id, question._id);
        for (const when of ['asked again', 'asked again twice']) {
          const filesPutBy = await putBy();
          expect(filesPutBy, when).to.deep.equal(put);
          await repo.deleteMessages([question._id], org, undefined, chat._id);
          const [again] = await repo.appendMessages(chat._id, org, [att('bob-1', { attachments: ['bob-1', 'ann-1'].map(file), senderId: ann, filesPutBy })]);
          question = again!;
          expect(await putBy(), `stored when ${when}`).to.deep.equal(put);
        }
        const before = await putBy();
        await repo.updateUserQueryContent(question._id, org, chat._id, 'edited', { attachments: ['bob-1', 'ann-1', 'ann-2'].map(file), putBy: ann });
        expect(await putBy(), 'edited').to.deep.equal([...put, { recordId: 'ann-2', userId: ann }]);
        await repo.updateUserQueryContent(question._id, org, chat._id, 'hi', { attachments: ['bob-1', 'ann-1'].map(file), putBy: before });
        expect(await putBy(), 'put back').to.deep.equal(put);
        // Who a file opens for goes by the name alone.
        expect(await holds(bob, 'bob-1')).to.equal(true);
        expect(await holds(ann, 'bob-1')).to.equal(false);
        for (const { dto } of await repo.listMessages(chat._id, { orgId: org })) expect(dto).to.not.have.property('filesPutBy');
      });

      it('an answer made again after a hand-over cites for whoever asked for it', async () => {
        const { org, bob, ann, chat, holds, citing } = await world();
        const [answer] = await repo.appendMessages(chat._id, org, [await citing('bob-2', { requestedBy: bob } as Partial<NewMessage>)]);
        await repo.transferOwners(org, [chat._id], bob, ann);
        expect(await holds(bob, 'bob-2')).to.equal(true);
        await repo.replaceMessage(answer!._id, org, await citing('bob-3', { requestedBy: ann } as Partial<NewMessage>));
        expect(await holds(bob, 'bob-3')).to.equal(false);
      });

      it("a member's answer cites for the member, by either of the fields that name them", async () => {
        const { org, bob, chat, holds, citing } = await world();
        const member = fx.newId();
        await repo.appendMessages(chat._id, org, [
          await citing('bob-2', { requestedBy: member } as Partial<NewMessage>),
          await citing('bob-3', { senderId: member } as Partial<NewMessage>),
          await citing('member-1', { requestedBy: member } as Partial<NewMessage>),
        ]);
        expect(await holds(bob, 'bob-2')).to.equal(false);
        expect(await holds(bob, 'bob-3')).to.equal(false);
        // The member never owned the chat: their own file counts all the same.
        expect(await holds(member, 'member-1')).to.equal(true);
      });

      it('a citation counts only where no message of the chat attaches the file', async () => {
        const { org, bob, chat, holds, citing } = await world();
        const member = fx.newId();
        await repo.appendMessages(chat._id, org, [
          att('bob-2', { senderId: member } as Partial<NewMessage>),
          await citing('bob-2'),
          await citing('bob-1', { requestedBy: member } as Partial<NewMessage>),
        ]);
        expect(await holds(bob, 'bob-2'), 'attached by the member').to.equal(false);
        expect(await holds(bob, 'bob-1'), 'attached by its owner').to.equal(true);
        const copy = await open(org, bob);
        await repo.appendMessages(copy._id, org, [await citing('bob-2')]);
        expect(await holds(bob, 'bob-2', copy._id), 'only cited there').to.equal(true);
        expect(await holds(bob, 'bob-2'), 'another chat changes nothing').to.equal(false);
      });

      it("an answer copied into someone else's fork cites for the fork's owner", async () => {
        const { org, bob, ann, holds, citing } = await world();
        const fork = await open(org, ann);
        await repo.appendMessages(fork._id, org, [
          await citing('bob-2', { requestedBy: bob, copied: true } as Partial<NewMessage>),
          await citing('ann-1', { requestedBy: bob, copied: true } as Partial<NewMessage>),
        ]);
        expect(await holds(bob, 'bob-2', fork._id)).to.equal(false);
        expect(await holds(ann, 'ann-1', fork._id)).to.equal(true);
      });

      it('a question removed from the chat holds no file', async () => {
        const { org, bob, chat, question, holds } = await world();
        expect(await holds(bob, 'bob-1')).to.equal(true);
        expect(await repo.retireMessages(chat._id, org, [question._id])).to.equal(1);
        expect(await holds(bob, 'bob-1')).to.equal(false);
      });

      it('erasing the chat takes with it whose it was and who put its files', async () => {
        const { org, bob, ann, chat, question, holds } = await world();
        await repo.transferOwners(org, [chat._id], bob, ann);
        await repo.discardSession(chat._id, org);
        expect(await repo.findById(chat._id)).to.equal(null);
        expect(await holds(bob, 'bob-1')).to.equal(false);
        expect(await repo.whoPutQuestionFiles(org, chat._id, question._id)).to.deep.equal([]);
      });
    });

    describe("a deleted record's text leaves the org's conversations", () => {
      const expect_rejects = async (work: () => Promise<unknown>): Promise<void> => {
        let failed = false;
        try {
          await work();
        } catch {
          failed = true;
        }
        expect(failed, 'expected a rejection').to.equal(true);
      };
      const toolParts = (text: string) =>
        [
          { type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed', resultPreview: text, resultSummary: text, resultView: { rows: [[text]] } },
          { type: 'sub_agent', runId: 'r', parts: [{ type: 'tool_call', toolCallId: 't2', toolName: 'fetch_record', status: 'completed', resultPreview: text }] },
          { type: 'text', content: `answer about ${text}`, isFinal: true },
        ] as never;
      const cleared = [
        { type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed' },
        { type: 'sub_agent', runId: 'r', parts: [{ type: 'tool_call', toolCallId: 't2', toolName: 'fetch_record', status: 'completed' }] },
      ];
      const meta = (org: string, recordId: string, over: Record<string, unknown> = {}) => ({
        orgId: org, recordId, mimeType: 'application/pdf', recordName: `${recordId}.pdf`, origin: 'UPLOAD', blockText: `block of ${recordId}`,
        connector: 'KB', sheetName: 'Salaries', topics: ['pay'], webUrl: `https://x.test/${recordId}`, blockNum: [4], pageNum: [2], ...over,
      });
      const listed = (sourcesRead: unknown) => (sourcesRead === undefined ? {} : { sourcesRead });
      const world = async () => {
        const org = fx.newId(), user = fx.newId();
        const [gone, kept, copy] = await repo.createCitations([
          { content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'gone') },
          { content: 'Q3 grew 12%', chunkIndex: 2, citationType: 'vectordb|document', metadata: meta(org, 'kept') },
          // A fork's copy of the first, as `withCopiedCitations` writes it.
          { content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'gone') },
        ]);
        const cites = (c: { _id: string }) => ({ citations: [{ citationId: c._id }] }) as Partial<NewMessage>;
        const s1 = await open(org, user);
        const [citing, legacy, other, remembered, learned] = await repo.appendMessages(s1._id, org, [
          botMsg('cites gone', { ...cites(gone!), parts: toolParts('Carol earns 185k'), sourcesRead: { recordIds: ['gone'], complete: true } } as Partial<NewMessage>),
          // From before `sourcesRead`, beside a row citing the record: what its tools read is unknown.
          botMsg('older answer', { parts: toolParts('older text') }),
          botMsg('cites kept', { ...cites(kept!), parts: toolParts('Q3 grew 12%'), sourcesRead: { recordIds: ['kept'], complete: true } } as Partial<NewMessage>),
          // A run that can't say what its tools read, and that a memory reached.
          botMsg('remembered', { parts: toolParts('remembered text'), reasoning: [{ content: 'Carol is paid most' }], ...listed(withMemories(undefined)) } as unknown as Partial<NewMessage>),
          // One that names what its memory was learned from.
          botMsg('learned', { parts: toolParts('learned text'), reasoning: [{ content: 'Carol earns most' }], ...listed(withMemories({ recordIds: ['gone'], told: ['gone'], complete: true })) } as unknown as Partial<NewMessage>),
        ]);
        const s2 = await open(org, user);
        const [reader] = await repo.appendMessages(s2._id, org, [
          botMsg('read, not cited', { parts: toolParts('Carol earns 185k'), sourcesRead: { recordIds: ['gone', 'kept'], complete: true } } as Partial<NewMessage>),
        ]);
        const s3 = await open(org, user);
        const [elsewhere] = await repo.appendMessages(s3._id, org, [botMsg('older, unrelated', { parts: toolParts('unrelated') })]);
        const fork = await open(org, user);
        const [forked] = await repo.appendMessages(fork._id, org, [botMsg('cites gone', { ...cites(copy!), parts: toolParts('Carol earns 185k') })]);
        return { org, gone: gone!, kept: kept!, copy: copy!, s1, s2, s3, fork, citing: citing!, legacy: legacy!, other: other!, remembered: remembered!, learned: learned!, reader: reader!, elsewhere: elsewhere!, forked: forked! };
      };
      const partsOf = async (sessionId: string, org: string, id: string) =>
        (await repo.listMessages(sessionId, { orgId: org })).map((r) => r.dto).find((m) => m._id === id)!.parts;

      it('keeps each citation of the record with its id and place and no text, fork copies included, and empties the tool results of the rows that cite or read it', async () => {
        const w = await world();
        expect(await repo.redactRecordText(w.org, ['gone'])).to.deep.equal({ citations: 2, messages: 6 });
        for (const c of await repo.getCitations([w.gone._id, w.copy._id], w.org)) {
          expect(c.content).to.equal('');
          expect(c.chunkIndex).to.equal(1);
          expect(c.metadata).to.deep.equal({
            orgId: w.org, recordId: 'gone', mimeType: 'application/pdf', origin: 'UPLOAD', connector: 'KB', blockNum: [4], pageNum: [2],
            recordVersion: 0, recordName: '', previewRenderable: false, hideWeburl: true, recordDeleted: true,
          });
        }
        expect(await partsOf(w.s1._id, w.org, w.citing._id)).to.deep.include.members(cleared);
        expect(await partsOf(w.s1._id, w.org, w.legacy._id)).to.deep.include.members(cleared);
        expect(await partsOf(w.s1._id, w.org, w.remembered._id)).to.deep.include.members(cleared);
        const stored = (await repo.listMessages(w.s1._id, { orgId: w.org })).map((r) => r.dto);
        // Its own words stay, as any answer's that can't say what it read; what its tools returned and what it thought don't.
        const remembered = stored.find((m) => m._id === w.remembered._id)!;
        expect(remembered.content).to.equal('remembered');
        expect(remembered.parts!.at(-1)).to.deep.include({ type: 'text', content: 'answer about remembered text' });
        expect(remembered.reasoning ?? []).to.deep.equal([]);
        expect(JSON.stringify(remembered)).to.not.include('paid most');
        const learned = stored.find((m) => m._id === w.learned._id)!;
        expect(learned).to.deep.include({ content: '', sourceRemoved: true });
        expect(JSON.stringify(learned)).to.not.match(/learned|earns most/);
        expect(await partsOf(w.s2._id, w.org, w.reader._id)).to.deep.include.members(cleared);
        expect(await partsOf(w.fork._id, w.org, w.forked._id)).to.deep.include.members(cleared);
        // An answer that used the record goes whole, one that also read a kept record included.
        expect((await partsOf(w.s1._id, w.org, w.citing._id))!.at(-1)).to.deep.include({ type: 'text', content: '' });
        expect((await repo.listMessages(w.s1._id, { orgId: w.org })).map((r) => r.dto.content)).to.not.include('cites gone');
        expect((await partsOf(w.s2._id, w.org, w.reader._id))!.at(-1)).to.deep.include({ type: 'text', content: '' });
      });

      it('keeps an answer that only counted the record; one that says anything more of it, or cannot say what it was given, goes', async () => {
        const org = fx.newId();
        const s = await open(org, fx.newId());
        const NONE = { recordIds: [], complete: true };
        const counted = { recordIds: ['gone', 'kept'], complete: true, counted: ['gone'] };
        const row = (name: string, over: Record<string, unknown>) =>
          botMsg(name, { parts: toolParts(name), sourcesRead: counted, sourcesGiven: NONE, ...over } as unknown as Partial<NewMessage>);
        const stay = {
          'counted only': {},
          'an earlier answer only counted it too': { sourcesGiven: { recordIds: ['kept'], read: ['gone'], counted: ['gone'], complete: true } },
        };
        const go = {
          'no such field': { sourcesRead: { recordIds: ['gone', 'kept'], complete: true } },
          'a malformed field': { sourcesRead: { ...counted, counted: ['gone', 7] } },
          'a field that is no list': { sourcesRead: { ...counted, counted: 'gone' } },
          'a list that is not whole': { sourcesRead: { ...counted, complete: false } },
          'an earlier answer used it': { sourcesGiven: { recordIds: ['gone'], complete: true } },
          'an earlier run read it': { sourcesGiven: { recordIds: [], read: ['gone'], complete: true } },
          'an earlier run read it as an agent': { sourcesGiven: { ...NONE, asAgents: [{ agentKey: 'a', recordIds: ['gone'] }] } },
          'what it was given is not whole': { sourcesGiven: { recordIds: [], complete: false } },
          'it does not say what it was given': { sourcesGiven: undefined },
        };
        const rows = await repo.appendMessages(s._id, org, Object.entries({ ...stay, ...go }).map(([name, over]) => row(name, over)));
        const reading = (await repo.rowsNamingRecords(org, ['gone'])).rowIds;
        expect(rows.filter((r) => [...reading].includes(r._id)).map((r) => r.content)).to.have.members(Object.keys(go));

        await repo.redactRecordText(org, ['gone']);

        const after = new Map((await repo.listMessages(s._id, { orgId: org })).map((r) => [r.dto._id, r.dto]));
        for (const [i, name] of Object.keys({ ...stay, ...go }).entries()) {
          const now = after.get(rows[i]!._id)!;
          if (name in stay) {
            expect(now.content, name).to.equal(name);
            expect(now.parts, name).to.deep.equal(toolParts(name));
          } else expect(now, name).to.deep.include({ content: '', sourceRemoved: true });
        }
        // The other record was read: its deletion takes the answers that stayed.
        await repo.redactRecordText(org, ['kept']);
        const left = (await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto.content).filter((c) => c in stay);
        expect(left).to.deep.equal([]);
      });

      it('finds an answer once by several deleted records it names, and by any one of them it read', async () => {
        const org = fx.newId();
        const s = await open(org, fx.newId());
        const named = (over: object) => ({ sourcesRead: { recordIds: ['a', 'b', 'c'], complete: true, ...over }, sourcesGiven: { recordIds: [], complete: true } }) as unknown as Partial<NewMessage>;
        const [read, partly] = await repo.appendMessages(s._id, org, [
          botMsg('read all', named({})), botMsg('counted two', named({ counted: ['a', 'b'] })), botMsg('counted all', named({ counted: ['a', 'b', 'c'] })),
        ]);
        expect([...(await repo.rowsNamingRecords(org, ['a', 'b', 'c', 'x'])).rowIds].sort()).to.deep.equal([read!._id, partly!._id].sort());
        expect((await repo.rowsNamingRecords(org, ['a', 'b', 'x'])).rowIds).to.deep.equal([read!._id]);
        expect((await repo.rowsNamingRecords(org, ['x'])).rowIds).to.deep.equal([]);
      });

      it('an answer that only counted the record stays though a later turn of the chat read it', async () => {
        const org = fx.newId();
        const s = await open(org, fx.newId());
        const NONE = { recordIds: [], complete: true };
        await repo.appendMessages(s._id, org, [
          botMsg('it is in 3 records', { sourcesRead: { recordIds: ['gone', 'kept'], complete: true, counted: ['gone'] }, sourcesGiven: NONE } as unknown as Partial<NewMessage>),
          botMsg('it says 185k', {
            sourcesRead: { recordIds: ['gone'], complete: true },
            sourcesGiven: { recordIds: ['kept'], read: ['gone'], counted: ['gone'], complete: true },
          } as unknown as Partial<NewMessage>),
        ]);
        await repo.redactRecordText(org, ['gone']);
        expect((await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto.content).slice(-2)).to.deep.equal(['it is in 3 records', '']);
      });

      it('an answer written again is judged by its own list', async () => {
        const org = fx.newId();
        const s = await open(org, fx.newId());
        const given = { sourcesGiven: { recordIds: [], complete: true } };
        const read = { ...given, sourcesRead: { recordIds: ['gone'], complete: true } } as unknown as Partial<NewMessage>;
        const counted = { ...given, sourcesRead: { recordIds: ['gone'], complete: true, counted: ['gone'] } } as unknown as Partial<NewMessage>;
        const [a, b] = await repo.appendMessages(s._id, org, [botMsg('read it', read), botMsg('counted it', counted)]);
        await repo.replaceMessage(a!._id, org, botMsg('counts it now', counted));
        await repo.replaceMessage(b!._id, org, botMsg('reads it now', read));
        await repo.redactRecordText(org, ['gone']);
        expect((await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto.content).slice(-2)).to.deep.equal(['counts it now', '']);
      });

      it("leaves other records' citations and rows, other conversations and other orgs alone, and changes nothing the second time", async () => {
        const w = await world();
        expect(await repo.redactRecordText(fx.newId(), ['gone'])).to.deep.equal({ citations: 0, messages: 0 });
        expect(await repo.redactRecordText(w.org, [])).to.deep.equal({ citations: 0, messages: 0 });
        await repo.redactRecordText(w.org, ['gone']);
        expect(await repo.redactRecordText(w.org, ['gone'])).to.deep.equal({ citations: 0, messages: 0 });
        const [kept] = await repo.getCitations([w.kept._id], w.org);
        expect(kept).to.deep.include({ content: 'Q3 grew 12%' });
        expect(kept!.metadata).to.include({ recordName: 'kept.pdf', blockText: 'block of kept' });
        expect(await partsOf(w.s1._id, w.org, w.other._id)).to.deep.equal(toolParts('Q3 grew 12%'));
        expect(await partsOf(w.s3._id, w.org, w.elsewhere._id)).to.deep.equal(toolParts('unrelated'));
      });

      it('finishes on a second call what a stopped one left: the rows of citations it already redacted', async () => {
        const w = await world();
        await repo.redactRecordText(w.org, ['gone']);
        // A row written after the first call (a fork copying rows while it ran) that still holds the text.
        const [late] = await repo.appendMessages(w.fork._id, w.org, [botMsg('cites gone', { citations: [{ citationId: w.copy._id }], parts: toolParts('Carol earns 185k') } as Partial<NewMessage>)]);
        expect(await repo.redactRecordText(w.org, ['gone'])).to.deep.equal({ citations: 0, messages: 1 });
        expect(await partsOf(w.fork._id, w.org, late!._id)).to.deep.include.members(cleared);
      });

      it("runs the caller's hook after the rows are cleared and before the citations are marked; a failing hook leaves them unmarked", async () => {
        const w = await world();
        const seen: string[] = [];
        await expect_rejects(() =>
          repo.redactRecordText(w.org, ['gone'], {
            beforeMarking: async () => {
              const [row] = (await repo.listMessages(w.s1._id, { orgId: w.org })).map((r) => r.dto).filter((m) => m._id === w.citing._id);
              seen.push(JSON.stringify(row!.parts));
              const [cit] = await repo.getCitations([w.gone._id], w.org);
              seen.push(cit!.content);
              throw new Error('saved searches down');
            },
          }),
        );
        expect(seen[0]).to.not.include('resultPreview');
        expect(seen[1]).to.equal('Carol earns 185k');
        const [still] = await repo.getCitations([w.gone._id], w.org);
        expect(still!.content).to.equal('Carol earns 185k');
        expect((await repo.listCitedRecordIds(w.org, null, 100)).recordIds).to.include('gone');
      });

      it('a Compare branch that copied the thread before the rows were cleared, and wrote it before the citations were marked, is cleared too', async () => {
        const w = await world();
        // What the branch's copy read (`createCompareBranch`): the thread before the redaction reached it. It shares the
        // thread's citations, and lands between the row pass and the marking.
        const read = (await repo.listMessages(w.s1._id, { orgId: w.org })).map((r) => r.dto).filter((m) => m.messageType === 'bot_response');
        const branch = await open(w.org, fx.newId());
        let copies: Array<{ _id: string }> = [];
        await repo.redactRecordText(w.org, ['gone'], {
          beforeMarking: async () => {
            copies = await repo.appendMessages(branch._id, w.org, read.map((m) => botMsg(m.content, {
              citations: m.citations, parts: m.parts, ...(m.sourcesRead ? { sourcesRead: m.sourcesRead } : {}),
            } as Partial<NewMessage>)));
          },
        });
        const [citing, legacy, other] = copies;
        expect(await partsOf(branch._id, w.org, citing!._id)).to.deep.include.members(cleared);
        expect(await partsOf(branch._id, w.org, legacy!._id)).to.deep.include.members(cleared);
        expect(await partsOf(branch._id, w.org, other!._id)).to.deep.equal(toolParts('Q3 grew 12%'));
      });

      describe('an answer that used a deleted record is removed whole', () => {
        const LABEL = {
          v: 5, ver: '', contentHash: '', parents: [], complete: true, tagset: 1, pub: false,
          direct: { records: ['gone', 'kept'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
        };
        const mixedText = 'Carol earns 185k [1]. Q3 grew 12% [2].';
        const proseWorld = async (over: Partial<NewSession> = {}) => {
          const org = fx.newId(), user = fx.newId();
          const [gone, kept] = await repo.createCitations([
            { content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'gone') },
            { content: 'Q3 grew 12%', chunkIndex: 2, citationType: 'vectordb|document', metadata: meta(org, 'kept') },
          ]);
          const both = [{ citationId: gone!._id }, { citationId: kept!._id }];
          const s = await open(org, user, over);
          const [mixed, only, steered, citesOnly, readOnly, unrelated] = await repo.appendMessages(s._id, org, [
            botMsg(mixedText, {
              citations: both, sourcesRead: { recordIds: ['gone', 'kept'], complete: true }, runId: 'run-1', provenance: LABEL,
              parts: [
                { type: 'reasoning', content: 'Carol is paid most' },
                { type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed', args: '{"q":"Carol pay"}', argsSummary: 'Carol pay', step: { query: 'Carol pay' }, resultPreview: 'Carol 185k' },
                { type: 'sub_agent', runId: 'r', content: 'looked at the salaries', parts: [{ type: 'text', content: mixedText }] },
                { type: 'text', content: mixedText, isFinal: true },
              ],
              reasoning: [{ content: 'Carol is paid most' }],
              followUpQuestions: [{ question: "What is Carol's bonus?", confidence: 'High' }],
              notFound: { subject: 'gone.pdf', hits: 0, line: 'I found nothing on gone.pdf.', near: [] },
              limits: { items: [], line: 'I could not open gone.pdf.' },
              referenceData: [
                { name: 'gone.pdf', webUrl: 'https://x.test/gone', type: 'file', app: 'kb' },
                { name: 'Q3 deck', id: 'kept', type: 'file', app: 'kb' },
                // Named by the tool's own id, as most entries are: nothing shows it is a record the answer still read.
                { name: 'PAY-7', id: '10077', type: 'issue', app: 'jira' },
              ],
            } as unknown as Partial<NewMessage>),
            botMsg('Carol earns 185k [1].', {
              citations: [{ citationId: gone!._id }], sourcesRead: { recordIds: ['gone'], complete: true },
              parts: [{ type: 'text', content: 'Carol earns 185k [1].', isFinal: true }],
            } as unknown as Partial<NewMessage>),
            botMsg('Q3 grew 12% [2].', {
              citations: both, sourcesRead: { recordIds: ['gone', 'kept'], complete: true },
              parts: [
                { type: 'text', content: 'Carol earns 185k [1].' },
                { type: 'user_input', content: 'and Q3?', messageSeq: 1, consumed: true },
                { type: 'text', content: 'Q3 grew 12% [2].', isFinal: true },
              ],
            } as unknown as Partial<NewMessage>),
            // Cites the record without having read it by `sourcesRead` (a copy's answer).
            botMsg(mixedText, {
              citations: both, sourcesRead: { recordIds: ['kept'], complete: true },
              parts: [{ type: 'tool_call', toolCallId: 't9', toolName: 'search', status: 'completed', args: '{"q":"Q3"}' }],
              reasoning: [{ content: 'Q3 first' }],
            } as unknown as Partial<NewMessage>),
            // Read the record without citing it: what it wrote from it cannot be told apart.
            botMsg('Pay is uneven. Q3 grew 12% [2].', {
              citations: [{ citationId: kept!._id }], sourcesRead: { recordIds: ['gone', 'kept'], complete: true },
              parts: [{ type: 'text', content: 'Pay is uneven. Q3 grew 12% [2].', isFinal: true }],
            } as unknown as Partial<NewMessage>),
            // Neither cited nor read it.
            botMsg('Q3 grew 12% [2].', {
              citations: [{ citationId: kept!._id }], sourcesRead: { recordIds: ['kept'], complete: true },
              parts: [{ type: 'text', content: 'Q3 grew 12% [2].', isFinal: true }],
            } as unknown as Partial<NewMessage>),
          ]);
          const stamp = { createdAt: new Date(), updatedAt: new Date() };
          const [card, unlinked, otherRun] = await repo.appendMessages(s._id, org, [
            { messageType: 'tool_call', content: '', tools: [{ toolName: 'pay_card', toolResult: { rows: [['Carol', '185k']] } }], runId: 'run-1', ...stamp },
            { messageType: 'tool_call', content: '', tools: [{ toolName: 'pay_card', toolResult: { recordId: 'gone', rows: [['Carol', '185k']] } }], ...stamp },
            { messageType: 'tool_call', content: '', tools: [{ toolName: 'deck_card', toolResult: { rows: [['Q3', '12%']] } }], runId: 'run-2', ...stamp },
          ] as unknown as NewMessage[]);
          return { org, user, s, goneCitation: gone!._id, mixed: mixed!, only: only!, steered: steered!, citesOnly: citesOnly!, readOnly: readOnly!, unrelated: unrelated!, card: card!, unlinked: unlinked!, otherRun: otherRun! };
        };
        const rowOf = async (w: { org: string; s: { _id: string } }, id: string) =>
          (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto).find((m) => m._id === id)! as unknown as Record<string, any>;
        const textsOf = (parts: Array<Record<string, any>>): string[] =>
          parts.flatMap((p) => [...(p.type === 'text' ? [p.content as string] : []), ...textsOf((p.parts ?? []) as Array<Record<string, any>>)]);
        const linkedIds = (row: Record<string, any>): string[] =>
          ((row.citations ?? []) as Array<{ citationId?: unknown }>).map((c) => String(c.citationId));

        /** A unit that takes a card and then its answer, and a redaction that takes them the other way round, at once. */
        const metAtTheCard = async () => {
          // No other run holds the chat: none could be reserved then.
          const w = await proseWorld({ status: 'Complete' });
          const before = await rowOf(w, w.readOnly._id);
          expect(before.content, 'the answer names the record').to.not.equal('');
          const run = (await repo.reserveRun(CHAT, w.s._id, actor(w.org, w.user), 300))!;
          let attempts = 0;
          let deadlocks = 0;
          const stop = onPlatformEvent('db.unit_of_work.retried', ({ cause }) => {
            if (cause === '40P01') deadlocks += 1;
          });
          let redaction: Promise<unknown> | undefined;
          await uow.run(async (tx) => {
            attempts += 1;
            expect(await repo.holdRun(run, tx)).to.equal(true);
            await repo.retireMessages(w.s._id, w.org, [w.card._id], w.user, tx);
            if (!redaction) {
              // It takes the answers and waits for the card; the answer below is then asked for the other way round.
              // In a unit of its own: started here it would join this one, and never meet it.
              redaction = outsideUnit(() => repo.redactRecordText(w.org, ['gone']));
              redaction.catch(() => undefined);
              // One that never waits did not meet the unit: `met` says so, and the rows still have to be right.
              if (fx.redactionWaits) await fx.redactionWaits().catch(() => undefined);
              else await new Promise((resolve) => setTimeout(resolve, 500));
            }
            expect(await repo.replaceMessage(w.readOnly._id, w.org, botMsg('the new answer', { sourcesRead: { recordIds: ['kept'], complete: true } } as Partial<NewMessage>), tx)).to.not.equal(null);
          }, { org: w.org, user: w.user });
          await redaction;
          stop();
          return { w, met: deadlocks + attempts - 1 };
        };

        it('a unit that takes a card before its answer and a redaction, which takes them the other way round, both finish', async function () {
          this.timeout(30_000);
          const { w } = await metAtTheCard();
          const rows = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto);
          expect(rows.map((r) => r._id)).to.not.include(w.card._id);
          expect((await rowOf(w, w.readOnly._id)).content, 'it reads another record only').to.equal('the new answer');
          expect((await rowOf(w, w.mixed._id)).content).to.equal('');
          expect(JSON.stringify(rows)).to.not.include('185k');
        });

        it('and the two do meet: one of them is stopped and runs again', async function () {
          if (!fx.transactional) this.skip();
          this.timeout(30_000);
          expect((await metAtTheCard()).met).to.be.greaterThan(0);
        });

        it('goes whole though it cited and read a kept record too: its text, steps, reasoning, follow-ups, references and sources', async () => {
          const w = await proseWorld();
          await repo.redactRecordText(w.org, ['gone']);
          const row = await rowOf(w, w.mixed._id);
          expect(row.content).to.equal('');
          expect(textsOf(row.parts)).to.deep.equal(['', '']);
          const parts = row.parts as Array<Record<string, any>>;
          expect(parts.find((p) => p.type === 'reasoning')!.content).to.equal('');
          expect(parts.find((p) => p.type === 'sub_agent')!.content).to.equal('');
          expect(parts.find((p) => p.type === 'tool_call')).to.deep.equal({ type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed' });
          expect(row.reasoning ?? []).to.deep.equal([]);
          expect(row.followUpQuestions ?? []).to.deep.equal([]);
          expect(row.referenceData ?? []).to.deep.equal([]);
          expect(row).to.not.have.any.keys('notFound', 'limits');
          // Only the link to the deleted record's own citation stays (marked deleted, no text): later passes find the row by it.
          expect(linkedIds(row)).to.deep.equal([w.goneCitation]);
          expect(row.sourceRemoved).to.equal(true);
        });

        it('goes whole when it cited the record without having read it, and when it read it without citing it', async () => {
          const w = await proseWorld();
          await repo.redactRecordText(w.org, ['gone']);
          const cited = await rowOf(w, w.citesOnly._id);
          expect(cited).to.deep.include({ content: '', sourceRemoved: true });
          expect(cited.reasoning ?? []).to.deep.equal([]);
          expect((cited.parts as Array<Record<string, any>>)[0]).to.not.have.property('args');
          const read = await rowOf(w, w.readOnly._id);
          expect(read).to.deep.include({ content: '', sourceRemoved: true });
          expect(read.citations ?? []).to.deep.equal([]);
        });

        it("leaves the question that asked it, and an answer that neither cited nor read the record, alone", async () => {
          const w = await proseWorld();
          await repo.redactRecordText(w.org, ['gone']);
          const question = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto as unknown as Record<string, any>).find((m) => m.messageType === 'user_query')!;
          expect(question.content).to.equal('hi');
          expect(question).to.not.have.property('sourceRemoved');
          const other = await rowOf(w, w.unrelated._id);
          expect(other.content).to.equal('Q3 grew 12% [2].');
          expect(other).to.not.have.property('sourceRemoved');
        });

        it("loses the arguments its approval cards show when it read the record, and settles a card still asking as expired", async () => {
          const org = fx.newId(), user = fx.newId();
          const [gone] = await repo.createCitations([{ content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'gone') }]);
          const s = await open(org, user);
          const [row] = await repo.appendMessages(s._id, org, [botMsg('Sent [1].', {
            citations: [{ citationId: gone!._id }], sourcesRead: { recordIds: ['gone', 'kept'], complete: true },
            parts: [
              { type: 'approval', interactionId: 'i1', toolCallId: 'c1', toolName: 'send_mail', status: 'approved',
                args: '{"body":"Carol earns 185k"}', argsSummary: 'Mail: Carol earns 185k', editedArgs: '{"body":"Carol earns 185k!"}' },
              { type: 'tool_call', toolCallId: 'c1', toolName: 'send_mail', status: 'completed', approvalAnswer: 'allowed',
                approval: { approvalId: 'a1', toolName: 'send_mail', arguments: { body: 'Carol earns 185k' } } },
              // Still asking, its arguments quoting the record's text without naming it.
              { type: 'approval', interactionId: 'i2', toolCallId: 'c2', toolName: 'post', status: 'pending', runId: 'run-9', args: '{"text":"Carol earns 185k"}' },
              { type: 'tool_call', toolCallId: 'c3', toolName: 'post', status: 'awaiting_approval', args: '{"text":"Carol earns 185k"}',
                approval: { approvalId: 'a3', toolName: 'post', argumentsPreview: '{"text":"Carol earns 185k"}' } },
              { type: 'text', content: 'Sent [1].', isFinal: true },
            ],
          } as unknown as Partial<NewMessage>)]);
          const first = await repo.redactRecordText(org, ['gone']);
          expect(first.approvals).to.deep.equal([{ interactionId: 'i2', runId: 'run-9' }, { approvalId: 'a3' }]);
          const parts = (await repo.listMessages(s._id, { orgId: org })).map((r) => r.dto).find((m) => m._id === row!._id)!.parts as unknown as Array<Record<string, any>>;
          expect(parts[0]).to.deep.equal({ type: 'approval', interactionId: 'i1', toolCallId: 'c1', toolName: 'send_mail', status: 'approved' });
          expect(parts[1]).to.deep.equal({
            type: 'tool_call', toolCallId: 'c1', toolName: 'send_mail', status: 'completed', approvalAnswer: 'allowed',
            approval: { approvalId: 'a1', toolName: 'send_mail' },
          });
          expect(parts[2]).to.deep.equal({
            type: 'approval', interactionId: 'i2', toolCallId: 'c2', toolName: 'post', status: 'expired', runId: 'run-9', expiredBy: 'redaction',
          });
          expect(parts[3]).to.deep.equal({
            type: 'tool_call', toolCallId: 'c3', toolName: 'post', status: 'blocked', approvalAnswer: 'expired', expiredBy: 'redaction',
            approval: { approvalId: 'a3', toolName: 'post' },
          });
          expect(parts[4]).to.deep.equal({ type: 'text', content: '', isFinal: true });
          // Said again on a retry, which changes nothing else: a caller that failed to refuse them refuses them then.
          const again = await repo.redactRecordText(org, ['gone']);
          expect(again).to.deep.equal({ citations: 0, messages: 0, approvals: first.approvals });
        });

        it('stays removed, unchanged, when another source it used is deleted later', async () => {
          const org = fx.newId(), user = fx.newId();
          const [a, b] = await repo.createCitations([
            { content: 'A grew', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'a-src') },
            { content: 'B fell', chunkIndex: 2, citationType: 'vectordb|document', metadata: meta(org, 'b-src') },
          ]);
          const s = await open(org, user);
          const text = 'A grew [1]. B fell [2]. Overall the quarter was mixed.';
          const [row] = await repo.appendMessages(s._id, org, [botMsg(text, {
            citations: [{ citationId: a!._id }, { citationId: b!._id }], sourcesRead: { recordIds: ['a-src', 'b-src'], complete: true },
            parts: [{ type: 'text', content: text, isFinal: true }],
          } as unknown as Partial<NewMessage>)]);
          const read = async () => (await rowOf({ org, s }, row!._id)) as Record<string, any>;
          await repo.redactRecordText(org, ['a-src']);
          const removed = await read();
          expect(removed).to.deep.include({ content: '', sourceRemoved: true });
          expect(linkedIds(removed)).to.deep.equal([a!._id]);
          await repo.redactRecordText(org, ['b-src']);
          expect({ ...(await read()), updatedAt: undefined }).to.deep.equal({ ...removed, updatedAt: undefined });
        });

        it("stays beside a citing answer when it cannot say what it read and has no steps", async () => {
          const org = fx.newId(), user = fx.newId();
          const [gone] = await repo.createCitations([{ content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'gone') }]);
          const s = await open(org, user);
          const [, older] = await repo.appendMessages(s._id, org, [
            botMsg('Carol earns 185k [1].', { citations: [{ citationId: gone!._id }], sourcesRead: { recordIds: ['gone'], complete: true } } as unknown as Partial<NewMessage>),
            // Migrated from before `sourcesRead`: no steps kept.
            botMsg('An older answer.', { reasoning: [{ content: 'Carol is paid most' }] } as unknown as Partial<NewMessage>),
          ]);
          await repo.redactRecordText(org, ['gone']);
          const kept = await rowOf({ org, s }, older!._id);
          expect(kept.content).to.equal('An older answer.');
          expect(kept.reasoning ?? []).to.deep.equal([]);
          expect(kept).to.not.have.property('sourceRemoved');
        });

        /** One chat with rows that hold no `sourcesRead`: an answer citing the record, and answers that name nothing of it. */
        const unreadWorld = async () => {
          const org = fx.newId(), user = fx.newId();
          const [gone, kept] = await repo.createCitations([
            { content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'gone') },
            { content: 'Q3 grew 12%', chunkIndex: 2, citationType: 'vectordb|document', metadata: meta(org, 'kept') },
          ]);
          const s = await open(org, user);
          const text = (content: string) => ({ type: 'text', content, isFinal: true });
          const [citing, plain, steps, bare] = await repo.appendMessages(s._id, org, [
            botMsg('Carol earns 185k [1].', {
              contentFormat: 'MARKDOWN', citations: [{ citationId: gone!._id }], followUpQuestions: [],
              parts: [{ type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed', args: '{"q":"pay"}', resultPreview: 'Carol 185k' }, text('Carol earns 185k [1].')],
            } as unknown as Partial<NewMessage>),
            botMsg('Paris is the capital of France.', {
              contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [{ question: 'And of Italy?', confidence: 'High' }],
              parts: [text('Paris is the capital of France.')],
            } as unknown as Partial<NewMessage>),
            botMsg('Q3 grew 12% [1].', {
              contentFormat: 'MARKDOWN', citations: [{ citationId: kept!._id }], followUpQuestions: [],
              reasoning: [{ content: 'Look at Q3' }],
              parts: [{ type: 'reasoning', content: 'Look at Q3' }, { type: 'tool_call', toolCallId: 't2', toolName: 'search', status: 'completed', args: '{"q":"Q3"}', resultPreview: 'Q3 12%' }, text('Q3 grew 12% [1].')],
              referenceData: [{ name: 'gone.pdf', webUrl: 'https://x.test/gone' }, { name: 'Q3 deck', id: 'kept' }],
            } as unknown as Partial<NewMessage>),
            botMsg('Hello!', { contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [] } as unknown as Partial<NewMessage>),
          ]);
          return { org, s, citing: citing!, plain: plain!, steps: steps!, bare: bare! };
        };

        it('beside a citing answer, what is left of each answer that cannot say what it read', async () => {
          const w = await unreadWorld();
          await repo.redactRecordText(w.org, ['gone']);
          expect(await rowOf(w, w.citing._id)).to.deep.include({ content: '', sourceRemoved: true });
          const plain = await rowOf(w, w.plain._id);
          expect(plain).to.not.have.property('sourceRemoved');
          expect(plain.content).to.equal('Paris is the capital of France.');
          expect(textsOf(plain.parts)).to.deep.equal(['Paris is the capital of France.']);
          expect(plain.followUpQuestions).to.have.length(1);
          // Its tool results and reasoning may hold the record's text, and a reference names the record: those go, its answer stays.
          const steps = await rowOf(w, w.steps._id);
          expect(steps).to.not.have.property('sourceRemoved');
          expect(steps.content).to.equal('Q3 grew 12% [1].');
          expect(textsOf(steps.parts)).to.deep.equal(['Q3 grew 12% [1].']);
          expect(steps.parts[0]).to.deep.equal({ type: 'reasoning', content: '' });
          expect(steps.parts[1]).to.deep.equal({ type: 'tool_call', toolCallId: 't2', toolName: 'search', status: 'completed', args: '{"q":"Q3"}' });
          expect(steps.reasoning ?? []).to.deep.equal([]);
          expect(steps.referenceData).to.deep.equal([{ name: 'Q3 deck', id: 'kept' }]);
          expect(linkedIds(steps)).to.have.length(1);
          // It holds no step, reasoning, follow-up question or reference: nothing in it is looked at.
          const bare = await rowOf(w, w.bare._id);
          expect(bare.content).to.equal('Hello!');
          expect(bare).to.not.have.property('sourceRemoved');
          const question = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto).find((m) => m.messageType === 'user_query')!;
          expect(question.content).to.equal('hi');
          expect((await repo.redactRecordText(w.org, ['gone'])).messages).to.equal(0);
        });

        it("clears the results of its run's cards, and of a card that names no run but names the record; another run's stay", async () => {
          const w = await proseWorld();
          await repo.redactRecordText(w.org, ['gone']);
          expect((await rowOf(w, w.card._id)).tools).to.deep.equal([{ toolName: 'pay_card' }]);
          expect((await rowOf(w, w.unlinked._id)).tools).to.deep.equal([{ toolName: 'pay_card' }]);
          expect((await rowOf(w, w.otherRun._id)).tools).to.deep.equal([{ toolName: 'deck_card', toolResult: { rows: [['Q3', '12%']] } }]);
        });

        it("keeps the label of a redacted answer current: it is restamped for the new text", async () => {
          const w = await proseWorld();
          expect(labelStateOf((await repo.listMessageLabels(w.org, [w.mixed._id])).get(w.mixed._id)!)).to.equal('ok');
          await repo.redactRecordText(w.org, ['gone']);
          expect(labelStateOf((await repo.listMessageLabels(w.org, [w.mixed._id])).get(w.mixed._id)!)).to.equal('ok');
        });

        it("goes into the next turn's history as a removed answer with no content, a steered answer's segments included", async () => {
          const w = await proseWorld();
          await repo.redactRecordText(w.org, ['gone']);
          const turns = (await repo.listMessages(w.s._id, { orgId: w.org })).flatMap((r) => historyTurns(r.dto as unknown as IMessage));
          const history = JSON.stringify(turns);
          for (const removed of ['Carol', '185k', 'gone.pdf', 'x.test/gone', 'Carol pay', 'Q3 deck'])
            expect(history).to.not.include(removed);
          const removedTurns = turns.filter((t) => t.status === 'source_removed');
          // mixed, only, steered, citesOnly and readOnly: each one turn, empty, marked.
          expect(removedTurns).to.have.length(5);
          expect(removedTurns.every((t) => t.role === 'bot_response' && t.content === '')).to.equal(true);
          // The person's steering message stays: their own words.
          expect(turns.some((t) => t.role === 'user_query' && t.content === 'and Q3?')).to.equal(true);
          expect(history).to.include('Q3 grew 12% [2].');
        });

        it('changes nothing on a second run', async () => {
          const w = await proseWorld();
          await repo.redactRecordText(w.org, ['gone']);
          const before = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto);
          expect(await repo.redactRecordText(w.org, ['gone'])).to.deep.equal({ citations: 0, messages: 0 });
          const after = (await repo.listMessages(w.s._id, { orgId: w.org })).map((r) => r.dto);
          expect(JSON.stringify(after.map((m) => ({ ...m, updatedAt: undefined })))).to.equal(
            JSON.stringify(before.map((m) => ({ ...m, updatedAt: undefined }))),
          );
        });
      });

      it('lists a record as unfinished from its request until every step finished it, and again when a later request or an older version leaves it so', async () => {
        const org = fx.newId();
        const page = async () => (await repo.listUnfinishedRedactions(org, null, 100)).recordIds;
        const since = Date.now() - 60_000;
        expect(await page()).to.deep.equal([]);
        expect(await repo.redactionsSince(org, since)).to.equal(false);
        await repo.redactRecordText(org, ['b-gone', 'a-gone']);
        // Requested, its steps not all run yet: unfinished, in record order.
        expect(await page()).to.deep.equal(['a-gone', 'b-gone']);
        expect(await repo.redactionsSince(org, Date.now() + 60_000)).to.equal(true);
        await repo.finishRedaction(org, ['a-gone', 'b-gone']);
        expect(await page()).to.deep.equal([]);
        // Finished since the run started: a run admitted meanwhile checks its history; one admitted later does not.
        expect(await repo.redactionsSince(org, since)).to.equal(true);
        expect(await repo.redactionsSince(org, Date.now() + 60_000)).to.equal(false);
        // A new request makes it unfinished again until the caller finishes it.
        await repo.redactRecordText(org, ['a-gone']);
        expect(await page()).to.deep.equal(['a-gone']);
        await repo.finishRedaction(org, ['a-gone']);
        // A record an older release finished, before a later step existed, is run again.
        await fx.storeRawRedactionVersion(org, 'b-gone', CURRENT_REDACTION_VERSION - 1);
        expect(await page()).to.deep.equal(['b-gone']);
        await repo.redactRecordText(org, ['b-gone']);
        await repo.finishRedaction(org, ['b-gone']);
        expect(await page()).to.deep.equal([]);
        // Only the request that reached a record last finishes it: an earlier caller's finish leaves a later one's request open.
        await repo.requestRedaction(org, ['race'], 'first');
        await repo.requestRedaction(org, ['race'], 'second');
        await repo.finishRedaction(org, ['race'], 'first');
        expect(await page()).to.deep.equal(['race']);
        await repo.finishRedaction(org, ['race'], 'second');
        expect(await page()).to.deep.equal([]);
        // Two deletes overlap: the second requests the record while the first is still in its journal pass. The first
        // one's text pass must not take the record back, or its finish would close a request the second still runs.
        await repo.requestRedaction(org, ['overlap'], 'first');
        await repo.requestRedaction(org, ['overlap'], 'second');
        await repo.redactRecordText(org, ['overlap'], { request: 'first' });
        await repo.finishRedaction(org, ['overlap'], 'first');
        expect(await page()).to.deep.equal(['overlap']);
        await repo.redactRecordText(org, ['overlap'], { request: 'second' });
        await repo.finishRedaction(org, ['overlap'], 'second');
        expect(await page()).to.deep.equal([]);
        // A caller that names a request it never recorded still records the record, with that request.
        await repo.redactRecordText(org, ['unrecorded'], { request: 'own' });
        expect(await page()).to.deep.equal(['unrecorded']);
        await repo.finishRedaction(org, ['unrecorded'], 'own');
        expect(await page()).to.deep.equal([]);
        // Paged by record id; another org's records are not listed.
        await repo.redactRecordText(org, ['c', 'd', 'e']);
        expect(await repo.listUnfinishedRedactions(org, null, 2)).to.deep.equal({ recordIds: ['c', 'd'], next: 'd' });
        expect(await repo.listUnfinishedRedactions(org, 'd', 2)).to.deep.equal({ recordIds: ['e'], next: null });
        expect((await repo.listUnfinishedRedactions(fx.newId(), null, 100)).recordIds).to.deep.equal([]);
      });

      it('lists the finished redactions apart from the unfinished ones, paged by record id', async () => {
        const org = fx.newId();
        const both = async () => [
          (await repo.listUnfinishedRedactions(org, null, 100)).recordIds,
          (await repo.listUnfinishedRedactions(org, null, 100, { finished: true })).recordIds,
        ];
        await repo.requestRedaction(org, ['a', 'b', 'c', 'd'], 'r1');
        expect(await both()).to.deep.equal([['a', 'b', 'c', 'd'], []]);
        await repo.finishRedaction(org, ['a', 'b', 'd'], 'r1');
        expect(await both()).to.deep.equal([['c'], ['a', 'b', 'd']]);
        expect(await repo.listUnfinishedRedactions(org, null, 2, { finished: true })).to.deep.equal({ recordIds: ['a', 'b'], next: 'b' });
        expect(await repo.listUnfinishedRedactions(org, 'b', 2, { finished: true })).to.deep.equal({ recordIds: ['d'], next: null });
        // Finished by an older release, before a later step existed: unfinished at this one.
        await fx.storeRawRedactionVersion(org, 'a', CURRENT_REDACTION_VERSION - 1);
        // Requested again: unfinished until that request is finished too.
        await repo.requestRedaction(org, ['b'], 'r2');
        expect(await both()).to.deep.equal([['a', 'b', 'c'], ['d']]);
        expect((await repo.listUnfinishedRedactions(fx.newId(), null, 100, { finished: true })).recordIds).to.deep.equal([]);
      });

      it('says which records a redaction of the org was asked for, cited or not', async () => {
        const w = await world();
        expect(await repo.listRedactedRecordIds(w.org, ['gone', 'kept', 'never'])).to.deep.equal([]);
        await repo.redactRecordText(w.org, ['gone', 'held-nothing']);
        expect(await repo.listRedactedRecordIds(w.org, ['gone', 'kept', 'never', 'held-nothing', 'gone'])).to.deep.equal(['gone', 'held-nothing']);
        expect(await repo.listRedactedRecordIds(fx.newId(), ['gone'])).to.deep.equal([]);
        expect(await repo.listRedactedRecordIds(w.org, [])).to.deep.equal([]);
      });

      it('lists as finished only the records whose every redaction step ran, and none a newer request reopened', async () => {
        const org = fx.newId();
        await repo.requestRedaction(org, ['done', 'pending'], 'r1');
        await repo.redactRecordText(org, ['done', 'pending'], { request: 'r1' });
        expect(await repo.listRedactedRecordIds(org, ['done', 'pending'], { finished: true })).to.deep.equal([]);
        await repo.finishRedaction(org, ['done'], 'r1');
        expect(await repo.listRedactedRecordIds(org, ['done', 'pending'], { finished: true })).to.deep.equal(['done']);
        expect(await repo.listRedactedRecordIds(org, ['done', 'pending'])).to.deep.equal(['done', 'pending']);
        await repo.requestRedaction(org, ['done'], 'r2');
        expect(await repo.listRedactedRecordIds(org, ['done'], { finished: true })).to.deep.equal([]);
        expect(await repo.listRedactedRecordIds(fx.newId(), ['done'], { finished: true })).to.deep.equal([]);
      });

      it('takes back a redaction, finished or not, only for the request it was given', async () => {
        const org = fx.newId(), other = fx.newId();
        const refs = (o: string, ids: string[]) => repo.listRedactionRequests(o, ids);
        for (const o of [org, other]) await repo.requestRedaction(o, ['finished', 'open', 'again', 'kept'], 'r1');
        await repo.finishRedaction(org, ['finished'], 'r1');
        const read = await refs(org, ['finished', 'open', 'again', 'never']);
        expect(read).to.deep.equal(['finished', 'open', 'again'].map((recordId) => ({ recordId, request: 'r1' })));
        // Requested again after the caller read the requests: this one is a later caller's, and stays.
        await repo.requestRedaction(org, ['again'], 'r2');
        expect(await repo.withdrawRedactions(org, read)).to.equal(2);
        expect(await repo.listRedactedRecordIds(org, ['finished', 'open', 'again', 'kept'])).to.deep.equal(['again', 'kept']);
        expect((await repo.listUnfinishedRedactions(org, null, 100)).recordIds).to.deep.equal(['again', 'kept']);
        expect(await repo.withdrawRedactions(org, read)).to.equal(0);
        expect(await repo.withdrawRedactions(org, [])).to.equal(0);
        // Another org's request for the same ids is its own.
        expect(await repo.listRedactedRecordIds(other, ['finished', 'open'])).to.deep.equal(['finished', 'open']);
        // Nothing is left to check a run against once the last one is taken back.
        expect(await repo.withdrawRedactions(org, await refs(org, ['again', 'kept']))).to.equal(2);
        expect(await repo.redactionsSince(org, Date.now() - 60_000)).to.equal(false);
      });

      it('a redaction run again reopens only a request that still exists, and never brings one back', async () => {
        const w = await world(), org = w.org;
        const requested = (ids: string[]) => repo.listRedactedRecordIds(org, ids);
        await repo.requestRedaction(org, ['gone', 'kept'], 'r1');
        await repo.finishRedaction(org, ['gone', 'kept'], 'r1');
        const read = await repo.listRedactionRequests(org, ['gone', 'kept']);
        // The replay reached 'gone' first: the withdrawal of the request read before leaves it.
        expect(await repo.reopenRedactions(org, ['gone', 'never'], 'again')).to.deep.equal(['gone']);
        expect(await repo.withdrawRedactions(org, read)).to.equal(1);
        expect(await requested(['gone', 'kept', 'never'])).to.deep.equal(['gone']);
        expect((await repo.listUnfinishedRedactions(org, null, 100)).recordIds).to.deep.equal(['gone']);
        // The withdrawal reached 'kept' first: nothing is left to reopen, no request comes back and no text goes.
        expect(await repo.reopenRedactions(org, ['kept'], 'again')).to.deep.equal([]);
        expect(await repo.redactRecordText(org, ['kept'], { request: 'again', stillRequested: true })).to.deep.equal({ citations: 0, messages: 0 });
        expect(await requested(['kept'])).to.deep.equal([]);
        expect((await repo.listCitedRecordIds(org, null, 100)).recordIds).to.include.members(['gone', 'kept']);
        // The one still requested is cleared.
        await repo.redactRecordText(org, ['gone', 'kept'], { request: 'again', stillRequested: true });
        expect((await repo.listCitedRecordIds(org, null, 100)).recordIds).to.include('kept').and.not.include('gone');
        await repo.finishRedaction(org, ['gone'], 'again');
        expect((await repo.listUnfinishedRedactions(org, null, 100)).recordIds).to.deep.equal([]);
        // Another org's request is its own.
        expect(await repo.reopenRedactions(fx.newId(), ['gone'], 'x')).to.deep.equal([]);
      });

      it('takes back a request an older release recorded without its own id', async () => {
        const org = fx.newId();
        await repo.requestRedaction(org, ['old'], 'r1');
        await fx.storeRawRedactionVersion(org, 'old', CURRENT_REDACTION_VERSION);
        const read = await repo.listRedactionRequests(org, ['old']);
        expect(read).to.deep.equal([{ recordId: 'old', request: null }]);
        expect(await repo.withdrawRedactions(org, [{ recordId: 'old', request: 'r1' }])).to.equal(0);
        expect(await repo.withdrawRedactions(org, read)).to.equal(1);
        expect(await repo.listRedactedRecordIds(org, ['old'])).to.deep.equal([]);
      });

      it('a record only read by an answer that finished after its redaction is found and cleared by the next one', async () => {
        const org = fx.newId(), user = fx.newId();
        // The org's last record is deleted while a run that read it is still going: the redaction finds no text.
        expect(await repo.redactRecordText(org, ['last'])).to.deep.equal({ citations: 0, messages: 0 });
        const s = await open(org, user);
        const [late] = await repo.appendMessages(s._id, org, [
          botMsg('read, not cited', { parts: toolParts('Carol earns 185k'), sourcesRead: { recordIds: ['last'], complete: true } } as Partial<NewMessage>),
        ]);
        // What the sweep of an org whose graph is empty reads: the record is read, and a redaction already removed it.
        expect((await repo.listReadRecordIds(org, null, 100)).recordIds).to.deep.equal(['last']);
        expect(await repo.listRedactedRecordIds(org, ['last'])).to.deep.equal(['last']);
        expect(await repo.redactRecordText(org, ['last'])).to.deep.equal({ citations: 0, messages: 1 });
        expect(await partsOf(s._id, org, late!._id)).to.deep.include.members(cleared);
      });

      it('an answer that recorded no source is told apart from one that recorded nothing, on every read', async () => {
        const org = fx.newId(), user = fx.newId();
        const session = await open(org, user);
        const none = { recordIds: [], complete: true };
        const code = { recordIds: ['rec-1'], complete: true, allNamed: true };
        const given = {
          recordIds: ['rec-1'], urls: ['https://a.test/x'], read: ['rec-2'], mayLack: ['rec-2'], readCut: true, allNamed: true, complete: true,
        };
        const older = { recordIds: ['rec-1'], readCut: true, olderText: true, complete: true };
        await repo.appendMessages(session._id, org, [
          botMsg('read nothing', { sourcesRead: none, sourcesGiven: none } as Partial<NewMessage>),
          botMsg('not known'),
          botMsg('given some', { sourcesRead: code, sourcesGiven: given } as Partial<NewMessage>),
          botMsg('given older text', { sourcesRead: none, sourcesGiven: older } as Partial<NewMessage>),
        ]);
        const rows = await repo.listMessages(session._id, { orgId: org });
        const kept = rows
          .filter(({ dto }) => dto.messageType === 'bot_response')
          .map(({ dto }) => [dto.sourcesRead ?? null, dto.sourcesGiven ?? null]);
        expect(JSON.parse(JSON.stringify(kept))).to.deep.equal([[none, none], [null, null], [code, given], [none, older]]);
      });

      it('every plain answer after one that ran code is told that all is named, until one read what no list names', async () => {
        const org = fx.newId(), user = fx.newId();
        const label = { complete: false, sources: [] };
        for (const service of [false, true]) {
          const session = await open(org, user);
          const read = { recordIds: ['rec-1'], complete: true, ...(service && { asAgent: true }) };
          const code = { type: 'tool_call', toolCallId: 't1', toolName: 'run_code', status: 'completed' };
          /** The next answer, given what the stored rows before it say; whether all of that is named. */
          const next = async (named: boolean, parts: unknown[] = []): Promise<boolean> => {
            const rows = (await repo.listMessages(session._id, { orgId: org, withLabels: true })).map(({ dto }) => dto);
            const sourcesGiven = await sourcesGivenBy(viewerOf(user, org), rows, rows, { ownerId: user, agentChat: service });
            await repo.appendMessages(session._id, org, [
              userMsg('6 times 7'),
              botMsg('42', { label, parts, sourcesRead: { ...read, ...(named && { allNamed: true }) }, sourcesGiven } as unknown as Partial<NewMessage>),
            ]);
            return sourcesGiven.readCut !== true || sourcesGiven.allNamed === true;
          };
          const who = service ? 'a service agent' : 'an own agent';
          expect(await next(true, [code]), who).to.equal(true);
          for (const turn of [1, 2, 3]) expect(await next(true), `${who}, ${turn}`).to.equal(true);
          // One that asked a connector says nothing; the word of a later one doesn't make up for it.
          expect(await next(false, [{ ...code, toolName: 'jira__search' }]), who).to.equal(true);
          for (const turn of [1, 2]) expect(await next(true), `${who}, after it, ${turn}`).to.equal(false);
        }
      });

      it('an answer whose run was given its chat’s turns keeps an unknown label; what the next one is given is named by its lists', async () => {
        const org = fx.newId(), user = fx.newId();
        const none = { recordIds: [], complete: true };
        const next = async (sourcesRead: object): Promise<boolean> => {
          const session = await open(org, user);
          await repo.appendMessages(session._id, org, [
            userMsg('6 times 7'),
            botMsg('42', { label: { complete: false, sources: [] }, parts: [], sourcesRead, sourcesGiven: none } as unknown as Partial<NewMessage>),
          ]);
          const rows = (await repo.listMessages(session._id, { orgId: org, withLabels: true })).map(({ dto }) => dto);
          return (await sourcesGivenBy(viewerOf(user, org), rows, rows, { ownerId: user })).readCut !== true;
        };
        // The check may ask the store for the lists apart from the rows.
        setConversationRepository(repo);
        try {
          expect(await next({ ...none, callsCounted: true })).to.equal(true);
          expect(await next(none), 'its calls were not counted').to.equal(false);
          expect(await next({ ...none, callsCounted: true, complete: false }), 'not all it read is named').to.equal(false);
        } finally {
          setConversationRepository();
        }
      });

      describe('a follow-up in a chat stored by release 1.3.0', () => {
        /** An answer as 1.3.0 stored it: no list of its sources, no label, no run. */
        const search = { type: 'tool_call', toolCallId: 't1', toolName: 'knowledgegraph__search', args: '{"query":"launches"}', status: 'completed', resultPreview: 'found 3' };
        const text = (content: string) => ({ type: 'text', content, isFinal: true });
        const kinds: Array<[string, () => Partial<NewSession>, boolean]> = [
          ['a shared chat', () => ({}), false],
          ['a project chat', () => ({ projectId: fx.newId(), projectVisibility: 'project' }), false],
          ["an agent's chat", () => ({ sessionType: 'agent', agentKey: 'ag', conversationSource: 'agent_chat' }), true],
        ];
        /** What `rows` show to a reader who can open `opens`. */
        const seenBy = async (org: string, reader: string, owner: string, rows: MessageDto[], opens: string[], agentChat: boolean) => {
          const known = newReadable();
          for (const id of ['rec-1', 'rec-2', 'rec-3']) known.asked.add(`i:${id}`);
          for (const id of opens) known.ids.add(id);
          const seen = await redactMessagesFor(undefined as never, viewerOf(reader, org), rows as unknown as ViewerMessage[], () => owner, { known, agentChat });
          return seen
            .filter((m) => m.messageType !== 'user_query')
            .map((m) => ((m as { answerHidden?: unknown }).answerHidden === undefined ? 'shown' : 'hidden'));
        };
        /** A chat with an old answer from rec-1, `between`, an old answer from rec-2, and two follow-ups after the update. */
        const chat = async (over: Partial<NewSession>, between: Partial<NewMessage>[], agentChat: boolean) => {
          const org = fx.newId(), user = fx.newId();
          const session = await open(org, user, over);
          const cites = await repo.createCitations(['rec-1', 'rec-2'].map((recordId) => ({
            content: 'Tuesdays', chunkIndex: 1, citationType: 'vectordb', metadata: { orgId: org, recordId, recordName: recordId, mimeType: 'text/plain', origin: 'o' },
          })) as never);
          const cited = (i: number) => [{ citationId: cites[i]!._id }] as NewMessage['citations'];
          const old = (i: number) => botMsg('On Tuesdays [1].', { citations: cited(i), parts: [search, text('On Tuesdays [1].')] } as unknown as Partial<NewMessage>);
          const rows = async () => (await repo.listMessages(session._id, { orgId: org, withLabels: true })).map(({ dto }) => dto);
          await repo.appendMessages(session._id, org, [
            old(0),
            ...between.flatMap((row) => [userMsg('and now?'), botMsg('', row)]),
            userMsg('and then?'), old(1),
          ]);
          for (const said of ['Tuesdays.', 'Yes.']) {
            const before = await rows();
            const sourcesGiven = await sourcesGivenBy(viewerOf(user, org), before, before, { ownerId: user, agentChat });
            await repo.appendMessages(session._id, org, [
              userMsg('In one line.'),
              botMsg(said, { parts: [text(said)], sourcesRead: { recordIds: [], complete: true }, sourcesGiven } as unknown as Partial<NewMessage>),
            ]);
          }
          return { org, user, rows: await rows() };
        };
        /** Shown to a reader who can open both sources; hidden where one was closed since, on a page of its own too. */
        const holds = async (what: string, over: Partial<NewSession>, between: Partial<NewMessage>[], agentChat: boolean) => {
          const { org, user, rows } = await chat(over, between, agentChat);
          const reader = fx.newId();
          const both = ['rec-1', 'rec-2'];
          const see = (opens: string[], some = rows) => seenBy(org, reader, user, some, opens, agentChat);
          expect((await see(both)).slice(-3), what).to.deep.equal(['shown', 'shown', 'shown']);
          expect(await see(both, rows.slice(-1)), `${what}, the last page`).to.deep.equal(['shown']);
          for (const closed of both) {
            const opens = both.filter((id) => id !== closed);
            expect((await see(opens)).slice(-2), `${what}, ${closed} closed`).to.deep.equal(['hidden', 'hidden']);
            expect(await see(opens, rows.slice(-1)), `${what}, ${closed} closed, the last page`).to.deep.equal(['hidden']);
          }
          expect(await seenBy(org, user, user, rows, both, agentChat), `${what}, its asker`).to.not.include('hidden');
        };
        beforeEach(() => setConversationRepository(repo));
        afterEach(() => setConversationRepository());

        for (const [kind, over, agentChat] of kinds) {
          it(`${kind}: shows to a reader who can open its sources, and to nobody else`, () => holds(kind, over(), [], agentChat));

          it(`${kind}: a failure or an answer that was stopped changes nothing of it`, async () => {
            for (const [what, row] of Object.entries<unknown>({
              'a failure': { messageType: 'error', content: 'Please try again' },
              'stopped while thinking': { status: 'stopped', parts: [{ type: 'reasoning', content: 'Hm' }, text('')] },
              'stopped, from public pages': { content: 'Six', status: 'stopped', parts: [{ ...search, toolName: 'web_search' }, text('Six')] },
            }))
              await holds(`${kind}, ${what}`, over(), [row as Partial<NewMessage>], agentChat);
          });

          it(`${kind}: a failure or a stopped answer from after the update is judged by the lists it kept`, async () => {
            const lists = (recordIds: string[], complete = true) => ({
              runId: 'run-1', sourcesRead: { recordIds, complete, callsCounted: true, memories: false }, sourcesGiven: { recordIds: ['rec-1'], readCut: true, olderText: true, complete: true },
            });
            const all = ['rec-1', 'rec-2', 'rec-3'];
            for (const [what, cut] of Object.entries<object>({
              'a failure': { messageType: 'error', content: 'Please try again' },
              'a stopped answer': { content: 'It is', status: 'stopped', parts: [search, text('It is')] },
            })) {
              await holds(`${kind}, ${what} with whole lists`, over(), [{ ...cut, ...lists([]) } as Partial<NewMessage>], agentChat);
              const last = async (row: object, opens: string[]) => {
                const { org, user, rows } = await chat(over(), [row as Partial<NewMessage>], agentChat);
                expect(await seenBy(org, user, user, rows, all, agentChat), `${what}, its asker`).to.not.include('hidden');
                return (await seenBy(org, fx.newId(), user, rows, opens, agentChat)).slice(-2);
              };
              expect(await last({ ...cut, ...lists(['rec-3']) }, all), what).to.deep.equal(['shown', 'shown']);
              expect(await last({ ...cut, ...lists(['rec-3']) }, all.slice(0, 2)), `${what}, a source closed`).to.deep.equal(['hidden', 'hidden']);
              expect(await last({ ...cut, ...lists([], false) }, all), `${what}, a cut list`).to.deep.equal(['hidden', 'hidden']);
              expect(await last({ ...cut, runId: 'run-1' }, all), `${what}, no list`).to.deep.equal(['hidden', 'hidden']);
            }
          });

          it(`${kind}: stays with its asker after a stopped answer that names nothing of what it read`, async () => {
            const row = { content: 'It is', status: 'stopped', parts: [search, text('It is')] } as unknown as Partial<NewMessage>;
            const { org, user, rows } = await chat(over(), [row], agentChat);
            expect((await seenBy(org, fx.newId(), user, rows, ['rec-1', 'rec-2'], agentChat)).slice(-2)).to.deep.equal(['hidden', 'hidden']);
            expect(await seenBy(org, user, user, rows, ['rec-1', 'rec-2'], agentChat)).to.not.include('hidden');
          });
        }
      });

      it('a fork of a redacted citation copies it redacted', async () => {
        const w = await world();
        await repo.redactRecordText(w.org, ['gone']);
        const [stored] = await repo.getCitations([w.gone._id], w.org);
        const [again] = await repo.createCitations([{ content: stored!.content, chunkIndex: stored!.chunkIndex, citationType: stored!.citationType, metadata: stored!.metadata }]);
        const [read] = await repo.getCitations([again!._id], w.org);
        expect(read).to.deep.include({ content: '' });
        expect(read!.metadata).to.include({ recordDeleted: true, recordName: '' });
      });

      it("lists the records the org's answers say they read, by page of rows, leaving out live items", async () => {
        const org = fx.newId(), user = fx.newId();
        const s1 = await open(org, user);
        const read = (ids: string[]) => botMsg('a', { sourcesRead: { recordIds: ids, complete: true } } as Partial<NewMessage>);
        await repo.appendMessages(s1._id, org, [read(['r2', 'r1']), botMsg('no list'), read(['r1', 'live:drive:9']), read(['r3'])]);
        const otherOrg = fx.newId();
        await repo.appendMessages((await open(otherOrg, user))._id, otherOrg, [read(['other-org'])]);

        const all = await repo.listReadRecordIds(org, null, 100);
        expect(all.next).to.equal(null);
        expect([...all.recordIds].sort()).to.deep.equal(['r1', 'r2', 'r3']);
        const first = await repo.listReadRecordIds(org, null, 2);
        expect([...first.recordIds].sort()).to.deep.equal(['r1', 'r2']);
        expect(first.next).to.be.a('string');
        const second = await repo.listReadRecordIds(org, first.next, 2);
        expect(second).to.deep.equal({ recordIds: ['r3'], next: null });
        expect(await repo.listReadRecordIds(fx.newId(), null, 100)).to.deep.equal({ recordIds: [], next: null });
      });

      it("lists the records the org's unredacted citations name, in order and by page, leaving out web pages and live items", async () => {
        const org = fx.newId();
        await repo.createCitations([
          ...['r3', 'r1', 'r2', 'r1'].map((r, i) => ({ content: 'c', chunkIndex: i, citationType: 'vectordb|document', metadata: meta(org, r) })),
          { content: 'w', chunkIndex: 9, citationType: 'web|search', metadata: meta(org, 'web-1', { origin: 'WEB_SEARCH' }) },
          { content: 'l', chunkIndex: 9, citationType: 'vectordb|document', metadata: meta(org, 'live:drive:1', { sourceKind: 'live', externalRecordId: '1' }) },
          { content: 'g', chunkIndex: 9, citationType: 'vectordb|document', metadata: meta(org, 'r4', { origin: 'REPOSITORY' }) },
        ]);
        await repo.createCitations([{ content: 'c', chunkIndex: 0, citationType: 'vectordb|document', metadata: meta(fx.newId(), 'other-org') }]);
        const all = await repo.listCitedRecordIds(org, null, 100);
        expect(all).to.deep.equal({ recordIds: ['r1', 'r2', 'r3'], next: null });
        const first = await repo.listCitedRecordIds(org, null, 2);
        expect(first).to.deep.equal({ recordIds: ['r1'], next: 'r1' });
        expect(await repo.listCitedRecordIds(org, 'r1', 1)).to.deep.equal({ recordIds: ['r2'], next: 'r2' });
        // Only some records, another org's and a web page's among them.
        const asked = ['r3', 'r1', 'other-org', 'web-1', 'never'];
        expect(await repo.listCitedRecordIds(org, null, 100, asked)).to.deep.equal({ recordIds: ['r1', 'r3'], next: null });
        expect(await repo.listCitedRecordIds(org, 'r1', 100, asked)).to.deep.equal({ recordIds: ['r3'], next: null });
        expect(await repo.listCitedRecordIds(org, null, 100, [])).to.deep.equal({ recordIds: [], next: null });
        await repo.redactRecordText(org, ['r2']);
        expect((await repo.listCitedRecordIds(org, null, 100)).recordIds).to.deep.equal(['r1', 'r3']);
        expect(await repo.listCitedRecordIds(fx.newId(), null, 100)).to.deep.equal({ recordIds: [], next: null });
      });

      it('a record an answer cites and read is listed by the walk over what answers read, and said to be cited until its citations are redacted', async () => {
        const org = fx.newId(), user = fx.newId();
        const [cit] = await repo.createCitations([{ content: 'Carol earns 185k', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'both') }]);
        const s = await open(org, user);
        await repo.appendMessages(s._id, org, [
          botMsg('Carol earns 185k [1].', { citations: [{ citationId: cit!._id }], sourcesRead: { recordIds: ['both', 'only-read'], complete: true } } as unknown as Partial<NewMessage>),
        ]);
        // What the clean-up asks before it redacts a record that walk found: `both` waits, `only-read` does not.
        const found = [...(await repo.listReadRecordIds(org, null, 100)).recordIds].sort();
        expect(found).to.deep.equal(['both', 'only-read']);
        expect((await repo.listCitedRecordIds(org, null, 100, found)).recordIds).to.deep.equal(['both']);
        expect((await repo.listCitedRecordIds(fx.newId(), null, 100, found)).recordIds).to.deep.equal([]);
        await repo.redactRecordText(org, ['both']);
        expect((await repo.listCitedRecordIds(org, null, 100, found)).recordIds).to.deep.equal([]);
      });

      it('a chat citation never ends a page, so a graph citation of the same record id is still listed (MEM-V2-CIT-1a)', async () => {
        const org = fx.newId();
        await repo.createCitations([
          { content: '', chunkIndex: 0, citationType: 'vectordb|document', metadata: meta(org, 'shared-id', { sourceKind: 'chat', recordName: '' }) },
          { content: 'c', chunkIndex: 1, citationType: 'vectordb|document', metadata: meta(org, 'shared-id') },
          { content: 'c', chunkIndex: 2, citationType: 'vectordb|document', metadata: meta(org, 'z-last') },
        ]);
        const seen: string[] = [];
        let after: string | null = null;
        for (let i = 0; i < 5; i += 1) {
          const page: { recordIds: string[]; next: string | null } = await repo.listCitedRecordIds(org, after, 1);
          seen.push(...page.recordIds);
          if (page.next === null) break;
          after = page.next;
        }
        expect(seen).to.deep.equal(['shared-id', 'z-last']);
      });
    });

    it('sessions taken over from a person leave the named project with their shares: no other session of it does', async () => {
      const org = fx.newId(), user = fx.newId(), heir = fx.newId(), reader = fx.newId();
      const [project, elsewhere] = [fx.newId(), fx.newId()];
      const link = (projectId: string) => ({ projectId, projectVisibility: 'private' as const });
      const taken = await open(org, user, link(project));
      await repo.setSharing(CHAT, taken._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }] });
      const takenElsewhere = await open(org, user, link(elsewhere));
      const own = await open(org, user, link(project));
      const heirs = await open(org, heir, link(project));
      await repo.transferOwners(org, [taken._id, takenElsewhere._id], user, heir);
      expect(await repo.unlinkTakenFrom(fx.newId(), user, project), 'another org').to.deep.equal([]);
      expect(await repo.unlinkTakenFrom(org, 'not-an-id', project)).to.deep.equal([]);
      expect(await repo.unlinkTakenFrom(org, user, 'not-an-id')).to.deep.equal([]);
      expect(await repo.unlinkTakenFrom(org, user, project)).to.deep.equal([taken._id]);
      const free = (await repo.findById(taken._id))!;
      expect(free.projectId ?? null).to.equal(null);
      expect(free.projectVisibility ?? null).to.equal(null);
      expect(free.userId).to.equal(heir);
      expect((free.sharedWith ?? []).map((m) => m.userId)).to.deep.equal([reader]);
      for (const [kept, where] of [[takenElsewhere, elsewhere], [own, project], [heirs, project]] as const)
        expect((await repo.findById(kept._id))!.projectId).to.equal(where);
      expect(await repo.unlinkTakenFrom(org, user, project), 'again').to.deep.equal([]);
    });

    it('a person\'s sessions open to the named projects become private: nobody else\'s, no other project\'s, no other org\'s', async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const [project, elsewhere] = [fx.newId(), fx.newId()];
      const link = (projectId: string) => ({ projectId, projectVisibility: 'project' as const });
      const mine = await open(org, user, link(project));
      const theirs = await open(org, other, link(project));
      const otherProject = await open(org, user, link(elsewhere));
      const visibility = async (id: string) => (await repo.findById(id))!.projectVisibility;
      expect(await repo.closeToProjects(fx.newId(), user, [project]), 'another org').to.equal(0);
      expect(await repo.closeToProjects(org, user, [])).to.equal(0);
      expect(await repo.closeToProjects(org, user, ['not-an-id'])).to.equal(0);
      expect(await visibility(mine._id)).to.equal('project');
      expect(await repo.closeToProjects(org, user, [project, 'not-an-id'])).to.equal(1);
      expect(await visibility(mine._id)).to.equal('private');
      expect((await repo.findById(mine._id))!.projectId, 'still in it').to.equal(project);
      for (const untouched of [theirs, otherProject]) expect(await visibility(untouched._id)).to.equal('project');
      expect(await repo.closeToProjects(org, user, [project]), 'again').to.equal(0);
      // With the unit of work it is in: undone when that is.
      const failed = await uow.run(async (tx) => {
        expect(await repo.closeToProjects(org, user, [elsewhere], tx)).to.equal(1);
        throw new Error('boom');
      }, { org }).catch((error: Error) => error.message);
      expect(failed).to.equal('boom');
      if (fx.transactional) expect(await visibility(otherProject._id)).to.equal('project');
    });

    it("a person's deletion: their own sessions with whether they are shared; a shared one moves to an admin, who no longer holds a share", async () => {
      const org = fx.newId(), user = fx.newId(), reader = fx.newId(), admin = fx.newId();
      const own = await open(org, user);
      const shared = await open(org, user);
      await repo.setSharing(CHAT, shared._id, { isShared: true, sharedWith: [{ userId: reader, accessLevel: 'read' }, { userId: admin, accessLevel: 'write' }] });
      const project = fx.newId();
      const inProject = await open(org, user, { projectId: project, projectVisibility: 'project' });
      const kept = await open(org, user, { projectId: project, projectVisibility: 'private' });
      const gone = await open(org, user);
      await repo.softDelete(gone._id, actor(org, user));
      await open(org, reader);
      expect(await repo.listOwnedForHandover(org, user)).to.deep.equal(
        [
          { sessionId: own._id, shared: false }, { sessionId: shared._id, shared: true },
          { sessionId: inProject._id, shared: false, projectId: project }, { sessionId: kept._id, shared: false },
        ].sort((a, b) => a.sessionId.localeCompare(b.sessionId)),
      );
      expect(await repo.listOwnedForHandover(fx.newId(), user)).to.deep.equal([]);
      expect(await repo.transferOwners(org, [shared._id], reader, admin)).to.deep.equal([]);
      expect(await repo.transferOwners(org, [shared._id, 'bad'], user, admin)).to.deep.equal([shared._id]);
      // Moved already: a second transfer names none, so its caller retires and journals nothing again.
      expect(await repo.transferOwners(org, [shared._id], user, admin)).to.deep.equal([]);
      const moved = await repo.findById(shared._id);
      expect(moved).to.include({ userId: admin, initiator: admin });
      expect((moved!.sharedWith ?? []).map((m) => m.userId)).to.deep.equal([reader]);
      // Whose it was stays in the store (`listOwnedChatsHolding` reads it): no read or list of the chat returns it.
      expect(moved).to.not.have.property('metadata');
      const listed = (await repo.listSessions(q(org, admin))).rows;
      expect(listed).to.have.length(1);
      const summary = await repo.findVisibleSummary(q(org, admin, { id: shared._id }));
      // By property: where the row holds a Map, JSON would write it as `{}`.
      for (const read of [await repo.findLive(CHAT, shared._id, org), await repo.findDetail(CHAT, shared._id, org), (await repo.findHarnessSession(shared._id, org))!.session, summary, ...listed]) {
        expect(read).to.include({ _id: shared._id });
        expect(read).to.not.have.property('metadata');
        expect(JSON.stringify(read)).to.not.include(user);
      }
      await repo.setArchived(CHAT, shared._id, org, { by: admin });
      const archived = (await repo.searchArchived({ orgId: org, userId: admin, escapedSearch: 'chat', contentMatchIds: [], deletedAgentKeys: null, skip: 0, limit: 10 })).rows;
      expect(archived.map((r) => r._id)).to.deep.equal([shared._id]);
      expect(archived[0]).to.not.have.property('metadata');
      const agentKey = `agent-${fx.newId()}`;
      const agentChat = await open(org, user, { sessionType: 'agent', agentKey });
      expect(await repo.transferOwners(org, [agentChat._id], user, admin)).to.deep.equal([agentChat._id]);
      expect(await repo.renameSession(agent(agentKey), agentChat._id, org, 'renamed'), 'renamed').to.include({ title: 'renamed' }).and.not.have.property('metadata');
      await repo.setArchived(agent(agentKey), agentChat._id, org, { by: admin });
      const { groups } = await repo.listArchivedAgentGroups({ orgId: org, userId: admin, deletedAgentKeys: null, agentSkip: 0, agentLimit: 10, chatsPerAgent: 3 });
      expect(groups.flatMap((g) => g.conversations.map((c) => c._id))).to.deep.equal([agentChat._id]);
      expect(groups[0]!.conversations[0]).to.not.have.property('metadata');
      expect((await repo.listOwnedForHandover(org, user)).map((r) => r.sessionId)).to.have.members([own._id, inProject._id, kept._id]);
    });

    it("an org's deletion: every session id by id, sessions marked deleted for erasure once, the org's citations removed in batches", async () => {
      const org = fx.newId(), user = fx.newId();
      const a = await open(org, user);
      const b = await open(org, user);
      await repo.softDelete(b._id, actor(org, user));
      await open(fx.newId(), user);
      const ids = [a._id, b._id].sort();
      expect(await repo.listSessionIdsAfter(org, null, 10)).to.deep.equal(ids);
      expect(await repo.listSessionIdsAfter(org, ids[0]!, 10)).to.deep.equal([ids[1]]);
      expect(await repo.listSessionIdsAfter(org, null, 1)).to.deep.equal([ids[0]]);
      expect(await repo.markDeletedForErasure(org, [a._id, b._id, 'bad'], 100)).to.equal(2);
      expect(await repo.markDeletedForErasure(org, [a._id], 200)).to.equal(1);
      expect(await repo.markDeletedForErasure(fx.newId(), [a._id], 300)).to.equal(0);
      expect(await repo.findHarnessSession(a._id, org)).to.deep.include({ erasureRequestedAt: 100 });
      expect((await repo.findHarnessSession(a._id, org))!.session.isDeleted).to.equal(true);
      const meta = (recordId: string) => ({ orgId: org, recordId, mimeType: 'm', recordName: 'n', origin: 'o' });
      await repo.createCitations([1, 2, 3].map((i) => ({ content: 'c', chunkIndex: i, citationType: 't', metadata: meta(`r${String(i)}`) })));
      expect(await repo.deleteOrgCitations(fx.newId(), 10)).to.equal(0);
      expect(await repo.deleteOrgCitations(org, 2)).to.equal(2);
      expect(await repo.deleteOrgCitations(org, 2)).to.equal(1);
      expect(await repo.deleteOrgCitations(org, 2)).to.equal(0);
    });
  });

  describe('chat lifecycle (deleted chats)', () => {
    const FAR = Number.MAX_SAFE_INTEGER;
    const mine = <T extends { orgId: string }>(org: string, rows: T[]): T[] => rows.filter((r) => r.orgId === org);

    it('softDelete dates the delete, lists it as purgeable after its time only, and owes revocation until marked', async () => {
      const org = fx.newId(), user = fx.newId(), other = fx.newId();
      const s = await open(org, user);
      await repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [{ userId: other, accessLevel: 'read' }] });
      await repo.softDelete(s._id, actor(org, user));
      const [row] = mine(org, await repo.listPurgeable(FAR, null, 10_000));
      expect(row).to.deep.include({ id: s._id, ownerId: user, sharedWithUserIds: [other] });
      expect(row).to.not.have.property('accessRevokedAt');
      expect(mine(org, await repo.listPurgeable(row!.deletedAt - 1, null, 10_000))).to.deep.equal([]);
      expect(mine(org, await repo.listRevocationOwed(null, 10_000)).map((r) => r.id)).to.deep.equal([s._id]);
      await repo.markAccessRevoked(org, s._id, 123);
      expect(mine(org, await repo.listRevocationOwed(null, 10_000))).to.deep.equal([]);
      expect(mine(org, await repo.listPurgeable(FAR, null, 10_000))[0]).to.include({ accessRevokedAt: 123 });
    });

    it('lists by (deletedAt, id) after the cursor, never a live session', async () => {
      const org = fx.newId(), user = fx.newId();
      const a = await open(org, user);
      const b = await open(org, user);
      await open(org, user);
      await repo.softDelete(a._id, actor(org, user));
      await new Promise((resolve) => setTimeout(resolve, 5));
      await repo.softDelete(b._id, actor(org, user));
      const all = mine(org, await repo.listPurgeable(FAR, null, 10_000));
      expect(all.map((r) => r.id)).to.deep.equal([a._id, b._id]);
      const after = { deletedAt: all[0]!.deletedAt, id: all[0]!.id };
      expect(mine(org, await repo.listPurgeable(FAR, after, 10_000)).map((r) => r.id)).to.deep.equal([b._id]);
    });

    it('markAccessRevoked leaves a live session alone', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      await repo.markAccessRevoked(org, s._id, 1);
      expect(await repo.findOwned(CHAT, s._id, actor(org, user))).to.not.equal(null);
      expect(mine(org, await repo.listPurgeable(FAR, null, 10_000))).to.deep.equal([]);
    });

    it('markEphemeral hides its owner session only and makes it purgeable at once', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user);
      expect(await repo.markEphemeral(org, s._id, fx.newId())).to.equal(false);
      expect(await repo.markEphemeral(org, s._id, user)).to.equal(true);
      expect(await repo.findOwned(CHAT, s._id, actor(org, user))).to.equal(null);
      const [row] = mine(org, await repo.listPurgeable(0, null, 10_000));
      expect(row).to.include({ id: s._id, deletedAt: 0 });
      expect(row!.accessRevokedAt).to.be.a('number');
      expect(mine(org, await repo.listRevocationOwed(null, 10_000))).to.deep.equal([]);
    });

    it('lists a session attachment refs once, and which records the org messages carry, deleted sessions included', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, { ...userMsg('q'), attachments: [{ recordId: 'r1', virtualRecordId: 'v1' }, { recordId: 'r2' }] });
      await repo.appendMessages(s._id, org, [{ ...userMsg('again'), attachments: [{ recordId: 'r1', virtualRecordId: 'v1' }] }]);
      const refs = await repo.listSessionAttachmentRefs(org, s._id);
      expect([...refs].sort((x, y) => x.recordId.localeCompare(y.recordId))).to.deep.equal([
        { recordId: 'r1', virtualRecordId: 'v1' },
        { recordId: 'r2' },
      ]);
      await repo.softDelete(s._id, actor(org, user));
      expect((await repo.listCarriedAttachments(org, ['r1', 'r2', 'r3'])).sort()).to.deep.equal(['r1', 'r2']);
      expect(await repo.listCarriedAttachments(org, ['r1'], s._id)).to.deep.equal([]);
      expect(await repo.listCarriedAttachments(fx.newId(), ['r1'])).to.deep.equal([]);
      expect(await repo.listSessionAttachmentRefs(fx.newId(), s._id)).to.deep.equal([]);
    });

    it('liveOnly counts an upload as carried only while a chat that carries it is live', async () => {
      const org = fx.newId(), user = fx.newId();
      const carrying = () => open(org, user, {}, { ...userMsg('q'), attachments: [{ recordId: 'r1' }] });
      const ending = await carrying(), deleted = await carrying();
      await repo.softDelete(deleted._id, actor(org, user));
      expect(await repo.listCarriedAttachments(org, ['r1'], ending._id)).to.deep.equal(['r1']);
      expect(await repo.listCarriedAttachments(org, ['r1'], ending._id, { liveOnly: true })).to.deep.equal([]);
      await carrying();
      expect(await repo.listCarriedAttachments(org, ['r1'], ending._id, { liveOnly: true })).to.deep.equal(['r1']);
      expect(await repo.listCarriedAttachments(fx.newId(), ['r1'], ending._id, { liveOnly: true })).to.deep.equal([]);
    });

    it('pages expired temporary chats by (expiresAt, id); deleted, unexpired and ordinary chats are left out', async () => {
      const org = fx.newId(), user = fx.newId();
      // Long past, so chats other tests left behind sort after these.
      const at = (ms: number) => ({ isTemporary: true, expiresAt: new Date(ms) });
      const tied = [await open(org, user, at(1_000)), await open(org, user, at(1_000))].map((s) => s._id).sort();
      const last = await open(org, user, at(2_000));
      const deleted = await open(org, user, at(1_500));
      await repo.softDelete(deleted._id, actor(org, user));
      await open(org, user, at(Date.now() + 60_000));
      await open(org, user);
      const now = new Date();
      const ours = async (after: { expiresAt: number; id: string } | null, limit = 10_000) =>
        (await repo.listExpiredTemporary(now, after, limit)).filter((r) => r.orgId === org);
      const all = await ours(null);
      expect(all).to.deep.equal([
        { id: tied[0], orgId: org, userId: user, expiresAt: 1_000 },
        { id: tied[1], orgId: org, userId: user, expiresAt: 1_000 },
        { id: last._id, orgId: org, userId: user, expiresAt: 2_000 },
      ]);
      expect((await ours(all[0]!)).map((r) => r.id)).to.deep.equal([tied[1], last._id]);
      expect((await ours(all[0]!, 1)).map((r) => r.id)).to.deep.equal([tied[1]]);
      expect(await ours(all[2]!)).to.deep.equal([]);
    });
  });

  describe('a pick from a block of answer choices, read through this store', () => {
    /** The add-message step on this repository, as the user the token binds. */
    const step = async (org: string, user: string, sessionId: string, answers: unknown) => {
      setConversationRepository(repo);
      const req = { body: { query: 'Use the other copy', answers }, params: { conversationId: sessionId }, user: { userId: user, orgId: org } };
      let error: unknown;
      // The response the request answers: it finishes once the step is done, which releases a claim the step made.
      const res = new EventEmitter();
      try {
        await runWithOrgContext(makeOrgContext({ orgId: org, userId: user, kind: 'user', source: 'jwt', requestId: 'r1' }), () =>
          answerChoiceTurn(() => CHAT)(req as never, res as never, ((e?: unknown) => { error = e; }) as never),
        );
      } finally {
        res.emit('finish');
        setConversationRepository();
      }
      return { body: req.body as Record<string, unknown>, error };
    };
    const BLOCK = { id: 'blk-1', label: 'More sources', options: [{ id: 'o1', recordId: 'rec-a' }, { id: 'o2' }] };
    const PICK = [{ questionUuid: 'blk-1', optionIds: ['o1'] }];

    it('re-answers the saved question with the picked option, and refuses the block once a later turn used it', async () => {
      const org = fx.newId(), user = fx.newId();
      const s = await open(org, user, {}, userMsg('What is the leave policy?'));
      await repo.appendMessages(s._id, org, [botMsg('It is 20 days.', { answerChoices: BLOCK })]);
      const first = await step(org, user, s._id, PICK);
      expect(first.error).to.equal(undefined);
      expect(first.body[ANSWER_CHOICE_FIELD]).to.deep.equal({
        blockId: 'blk-1',
        options: [{ id: 'o1', recordId: 'rec-a' }],
        question: 'What is the leave policy?',
      });
      await repo.appendMessages(s._id, org, [{ ...userMsg('Use the other copy'), answers: PICK }, botMsg('It is 25 days.')]);
      const again = await step(org, user, s._id, PICK);
      // Refused from the saved messages, not by an earlier request still holding the block.
      expect(again.error).to.be.instanceOf(ConflictError);
      expect((again.error as Error).message).to.equal('This choice was already used');
    });
  });

  describe('the org a call runs as', () => {
    const refused = (p: Promise<unknown>): Promise<unknown> => p.then(() => 'answered', (e: unknown) => e);

    /** Org B's chat, filed under a project, with a question and a cited answer. */
    const orgBChat = async () => {
      const orgA = fx.newId(), orgB = fx.newId(), owner = fx.newId(), project = fx.newId();
      const s = await open(orgB, owner, { title: 'B', status: 'Complete', projectId: project, projectVisibility: 'private' }, userMsg('b question'));
      const [cit] = await repo.createCitations([{ content: 'c', chunkIndex: 1, citationType: 't', metadata: { orgId: orgB, mimeType: 'm', recordId: 'rec', recordName: 'n', origin: 'o' } }]);
      const [answer] = await repo.appendMessages(s._id, orgB, [botMsg('see here', { citations: [{ citationId: cit!._id }] } as Partial<NewMessage>)]);
      return { orgA, orgB, owner, project, s, answer: answer! };
    };

    it('reads nothing of a chat of another org by its id, and reads it as its own org', async () => {
      const { orgA, orgB, owner, s } = await orgBChat();
      const reads = (org: string) =>
        asOrg(org, owner, async () => ({
          findById: (await repo.findById(s._id))?._id ?? null,
          attachments: (await repo.listAttachmentsAndCitedRecords(s._id)).length,
        }));
      expect(await reads(orgA)).to.deep.equal({ findById: null, attachments: 0 });
      expect(await reads(orgB)).to.deep.equal({ findById: s._id, attachments: 2 });
    });

    it('changes nothing of a chat of another org by its id, and changes it as its own org', async () => {
      const { orgA, orgB, owner, project, s } = await orgBChat();
      const before = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
      const nothing = (v: unknown): boolean => v === null || v === false || v instanceof Error || (Array.isArray(v) && v.length === 0);
      const answers = await asOrg(orgA, owner, async () => {
        const out: Record<string, boolean> = {};
        const tried = async (name: string, p: Promise<unknown>) => {
          out[name] = nothing(await p.catch((e: unknown) => e));
        };
        await tried('recordRunState', repo.recordRunState(s._id, { title: 'A1' }));
        await tried('setTitle', repo.setTitle(s._id, 'A2'));
        await tried('setSharing', repo.setSharing(CHAT, s._id, { isShared: true, sharedWith: [] }));
        await tried('unlinkProject', repo.unlinkProject(project));
        return out;
      });
      expect(Object.keys(answers).filter((k) => !answers[k]), 'answered for another org').to.deep.equal([]);
      const after = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
      expect(after).to.include({ title: 'B', projectId: project, isShared: before.isShared, rev: before.rev, status: before.status });
      // As its own org, the same calls write.
      await asOrg(orgB, owner, async () => {
        expect(await repo.setTitle(s._id, 'B2')).to.include({ title: 'B2' });
        expect(await repo.unlinkProject(project)).to.deep.equal([s._id]);
      });
    });

    it('holds or touches no run of a chat of another org, and does as its own org', async () => {
      const { orgA, orgB, owner, s } = await orgBChat();
      const run = (await asOrg(orgB, owner, () => repo.reserveRun(CHAT, s._id, actor(orgB, owner), 0)))!;
      expect(run).to.include({ sessionId: s._id });
      const held = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
      await new Promise((resolve) => setTimeout(resolve, 5));
      await asOrg(orgA, owner, async () => {
        await repo.touchRun(s._id, run.runId);
        await repo.releaseRun(run);
      });
      const still = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
      expect(still).to.include({ status: held.status, lastActivityAt: held.lastActivityAt });
      await asOrg(orgB, owner, () => repo.releaseRun(run));
      expect((await asOrg(orgB, owner, () => repo.findById(s._id)))!.status).to.equal(run.previousStatus);
    });

    it('refuses an org a call names that is not the one it runs as', async () => {
      const { orgA, orgB, owner, s } = await orgBChat();
      const rev = (await asOrg(orgB, owner, () => repo.findById(s._id)))!.rev;
      const answered = await asOrg(orgA, owner, async () => {
        const out: string[] = [];
        const tried = async (name: string, p: Promise<unknown>) => {
          if (!((await refused(p)) instanceof Error)) out.push(name);
        };
        await tried('setSharing', repo.setSharing(CHAT, s._id, { sharedWith: [], orgId: orgB }));
        await tried('reserveChangeRevs', repo.reserveChangeRevs(s._id, orgB, 1));
        return out;
      });
      expect(answered, 'answered for a named org that is not the bound one').to.deep.equal([]);
      expect((await asOrg(orgB, owner, () => repo.findById(s._id)))!.rev).to.equal(rev);
    });

    it("claims no run of another org's chat with that org's actor", async () => {
      const { orgA, orgB, owner, s } = await orgBChat();
      const before = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
      const claimed = await asOrg(orgA, owner, () => repo.reserveRun(CHAT, s._id, actor(orgB, owner), 0).catch((e: unknown) => e));
      expect(claimed === null || claimed instanceof Error, 'claimed a run of another org').to.equal(true);
      expect(await asOrg(orgB, owner, () => repo.findById(s._id))).to.include({ status: before.status, rev: before.rev, lastActivityAt: before.lastActivityAt });
    });

    describe('a call that names an org runs only as the bound one', () => {
      const { unbound } = fx;
      /** The name of what each call threw (`answered` when it did not). */
      const tries = async (run: <T>(fn: () => Promise<T>) => Promise<T>, orgB: string, sessionId: string) => {
        const errorOf = (p: Promise<unknown>) => refused(p).then((e) => (e instanceof Error ? e.name : e));
        return {
          setSharing: await errorOf(run(() => unbound.setSharing(CHAT, sessionId, { isShared: true, sharedWith: [], orgId: orgB }))),
          reserveChangeRevs: await errorOf(run(() => unbound.reserveChangeRevs(sessionId, orgB, 1))),
        };
      };
      const unchanged = async (orgB: string, owner: string, sessionId: string, before: { rev?: number; isShared?: boolean }) =>
        expect(await asOrg(orgB, owner, () => repo.findById(sessionId))).to.include({ rev: before.rev, isShared: before.isShared });

      it('is refused with no org bound, and writes nothing', async () => {
        const { orgB, owner, s } = await orgBChat();
        const before = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
        expect(await tries((fn) => fn(), orgB, s._id)).to.deep.equal({ setSharing: 'MissingOrgContext', reserveChangeRevs: 'MissingOrgContext' });
        await unchanged(orgB, owner, s._id, before);
      });

      it('is refused in a system context, and writes nothing', async () => {
        const { orgB, owner, s } = await orgBChat();
        const before = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
        expect(await tries((fn) => system('contract', fn), orgB, s._id)).to.deep.equal({
          setSharing: 'SystemContextNotAllowed',
          reserveChangeRevs: 'SystemContextNotAllowed',
        });
        await unchanged(orgB, owner, s._id, before);
      });

      it('writes when bound to the org it names', async () => {
        const { orgB, owner, s } = await orgBChat();
        const before = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
        await asOrg(orgB, owner, async () => {
          expect(await unbound.setSharing(CHAT, s._id, { isShared: true, sharedWith: [], orgId: orgB })).to.include({ isShared: true });
          expect(await unbound.reserveChangeRevs(s._id, orgB, 1)).to.be.a('number');
        });
        const after = (await asOrg(orgB, owner, () => repo.findById(s._id)))!;
        expect(after.isShared).to.equal(true);
        expect(after.rev).to.be.greaterThan(before.rev as number);
      });
    });
  });
}
