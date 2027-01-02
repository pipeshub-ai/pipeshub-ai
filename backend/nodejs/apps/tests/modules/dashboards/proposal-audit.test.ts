/**
 * What the audit line of a saved dashboard may say of where it came from. "From a proposal" is said only of one an
 * answer of the same person suggested, word for word; whatever else a request claims, it came from the page.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as handOvers from '../../../src/libs/repositories/conversation/hand-overs/mongo';
import { getConversationRepository } from '../../../src/libs/repositories/conversation';
import {
  goneRecordsOf,
  rowWithoutRecords,
} from '../../../src/libs/repositories/conversation/record-redaction';
import { Logger } from '../../../src/libs/services/logger.service';
import { PART_AUTHOR_FIELD } from '../../../src/modules/agent-harness/domain/memory-parts';
import {
  proposalsInChats,
  type SavedDashboard,
} from '../../../src/modules/dashboards/services/proposal-origin';
import { assertNotLogged } from '../../helpers/mock-logger';
import { asRequestUser } from '../../helpers/request-org-context';
import { InMemoryChatStore, oid } from '../enterprise_search/controller/chat-test-harness';

const TITLE = 'Zanzibar title';
const VALUE = 'Zanzibar label';
/** As it is suggested: a new tile has no id yet. */
const suggested = () => ({
  schemaVersion: 1,
  title: TITLE,
  queries: { q: { where: [{ field: 'labels', in: [VALUE] }] } },
  tiles: [
    { type: 'number', title: 'All', width: 'third', query: 'q' },
    { type: 'number', title: 'Late', width: 'third', query: 'q' },
  ],
});
/** As the page saves it: every tile has the id it was given, and the keys stand in another order. */
const saved = (from = suggested()) => ({
  tiles: from.tiles.map((tile, n) => ({ id: `t${n + 1}`, ...tile })),
  queries: from.queries,
  title: from.title,
  schemaVersion: 1,
});

describe('where a saved dashboard came from', () => {
  afterEach(() => sinon.restore());

  const world = (row: Record<string, unknown> = {}, part: Record<string, unknown> = {}) => {
    sinon.restore();
    const store = new InMemoryChatStore();
    store.install();
    const [orgId, person, other] = [oid(), oid(), oid()];
    const chat = store.addSession({
      orgId, userId: person, initiator: person, title: 'Chat', sessionType: 'chat', isShared: true,
      sharedWith: [{ userId: other, accessLevel: 'write' }],
    });
    const stored = store.addMessage(chat, {
      messageType: 'bot_response',
      requestedBy: person,
      content: 'Here it is.',
      sourcesRead: { recordIds: ['r1'], complete: true },
      parts: [
        { type: 'text', content: 'Here it is.', isFinal: true },
        { type: 'dashboard_proposal', proposalId: 'dpr_1', definition: suggested(), ...part },
      ],
      ...row,
    } as never);
    const save: SavedDashboard = {
      orgId: String(orgId),
      userId: String(person),
      conversationId: String(chat._id),
      messageId: String(stored._id),
      proposalId: 'dpr_1',
      definition: saved(),
    };
    const origin = (more: Partial<SavedDashboard> = {}) =>
      asRequestUser({ orgId: String(orgId) }, () =>
        proposalsInChats(getConversationRepository).originOf({ ...save, ...more }));
    return { chat, stored, save, origin, other: String(other) };
  };

  it('"proposal": the same person, the same content, also of an answer that failed or was stopped', async () => {
    expect(await world().origin()).to.equal('proposal');
    expect(await world({ messageType: 'error' }).origin()).to.equal('proposal');
    expect(await world({ status: 'stopped' }).origin()).to.equal('proposal');
    // A row that names nobody is the chat's owner's.
    expect(await world({ requestedBy: undefined }).origin()).to.equal('proposal');
  });

  it('"page" for anybody else, a reader of that chat included', async () => {
    const { origin, other } = world();
    expect(await origin({ userId: other })).to.equal('page');
    const asked = world({ requestedBy: oid() });
    expect(await asked.origin(), "the owner of the chat, for a member's answer").to.equal('page');
    expect(await world({ requestedBy: undefined }).origin({ userId: other }), 'a row that names nobody').to.equal('page');
    expect(await world({ senderId: oid() }).origin(), 'a row that names two people').to.equal('page');
  });

  it('"page" for who took over the chat, "proposal" for whose it was when the answer was written', async () => {
    const { origin, chat, other } = world({ requestedBy: undefined });
    const before = String(chat.userId);
    Object.assign(chat, { userId: other });
    sinon.stub(handOvers, 'handedOverChats').resolves(new Map([[String(chat._id), { ownerId: other, handedOver: [{ from: before, seq: 5, at: new Date() }] }]]) as never);
    expect(await origin({ userId: other })).to.equal('page');
    expect(await origin({ userId: before })).to.equal('proposal');
  });

  it('"page" for a row copied from another chat that notes somebody else, or nobody', async () => {
    for (const note of [String(oid()), null])
      expect(await world({ copied: true, metadata: { [PART_AUTHOR_FIELD]: note } }).origin(), String(note)).to.equal('page');
  });

  it('"page" for another organisation', async () => {
    const { save } = world();
    const orgId = String(oid());
    const said = await asRequestUser({ orgId }, () => proposalsInChats(getConversationRepository).originOf({ ...save, orgId }));
    expect(said).to.equal('page');
  });

  it('"page" when a word, a number, a tile, its order or the dashboard it is for differs', async () => {
    const changed = (edit: (d: ReturnType<typeof saved>) => void) => {
      const definition = saved();
      edit(definition);
      return definition;
    };
    const { origin } = world();
    for (const definition of [
      changed((d) => { d.title = 'Other'; }),
      changed((d) => { d.queries.q.where[0]!.in = [VALUE, 'more']; }),
      changed((d) => { d.tiles.pop(); }),
      changed((d) => { d.tiles.reverse(); }),
      changed((d) => { (d.tiles[0] as Record<string, unknown>).note = 'x'; }),
      {}, null, 'text', { ...saved(), tiles: null },
    ])
      expect(await origin({ definition }), JSON.stringify(definition)).to.equal('page');
    expect(await origin({ proposalId: 'dpr_2' })).to.equal('page');
    expect(await origin({ dashboardId: 'dsh_1' }), 'a new one, saved over a dashboard').to.equal('page');
  });

  it('a suggested change counts for its own dashboard and the ids its tiles have', async () => {
    const kept = { ...suggested(), tiles: suggested().tiles.map((tile, n) => (n === 0 ? { id: 't1', ...tile } : tile)) };
    const { origin } = world({}, { definition: kept, dashboardId: 'dsh_1', baseVersion: 3 });
    expect(await origin({ dashboardId: 'dsh_1' })).to.equal('proposal');
    expect(await origin({ dashboardId: 'dsh_2' })).to.equal('page');
    expect(await origin()).to.equal('page');
    const moved = saved();
    moved.tiles[0]!.id = 't9';
    expect(await origin({ dashboardId: 'dsh_1', definition: moved })).to.equal('page');
  });

  it('"page" when the row is a question or a note, or the part is of another kind', async () => {
    expect(await world({ messageType: 'user_query' }).origin()).to.equal('page');
    expect(await world({}, { type: 'text' }).origin()).to.equal('page');
    expect(await world({ parts: null }).origin()).to.equal('page');
  });

  it('"page" once the answer or its chat is gone, or the ids are none', async () => {
    const { origin, stored } = world();
    expect(await origin({ messageId: String(oid()) })).to.equal('page');
    expect(await origin({ conversationId: String(oid()) })).to.equal('page');
    expect(await origin({ messageId: 'not an id' })).to.equal('page');
    expect(await origin({ conversationId: { $ne: null } as never })).to.equal('page');
    expect(await origin({ messageId: undefined, conversationId: undefined })).to.equal('page');
    (stored as { removedAt?: Date }).removedAt = new Date();
    expect(await origin()).to.equal('page');
  });

  it('"page" once a record the dashboard was made from is deleted: its words are gone from the answer', async () => {
    const { origin, stored } = world();
    const change = rowWithoutRecords(stored as never, goneRecordsOf(new Set(['r1']), []), true);
    Object.assign(stored, change);
    expect(JSON.stringify(stored.parts)).to.not.include('Zanzibar');
    expect(await origin()).to.equal('page');
    expect(await origin({ definition: {} }), 'an empty one equals nothing').to.equal('page');
  });

  it('a store that does not answer is no proof, stops nothing, and no line holds a word of the dashboard', async () => {
    const { save } = world();
    const logger = {
      debug: sinon.stub(Logger.prototype, 'debug'),
      info: sinon.stub(Logger.prototype, 'info'),
      warn: sinon.stub(Logger.prototype, 'warn'),
      error: sinon.stub(Logger.prototype, 'error'),
    };
    const failing = proposalsInChats(() => ({
      findMessage: () => Promise.reject(new Error(`could not read ${TITLE}`)),
      findById: () => Promise.resolve(null),
    }));
    expect(await failing.originOf(save)).to.equal('page');
    const lines = Object.values(logger).flatMap((level) => level.getCalls());
    expect(lines.map(({ args }) => args[0]), 'the failure is said, once').to.deep.equal(['dashboard.proposal_unread']);
    // Whole, an error inside another field included.
    assertNotLogged(logger, 'Zanzibar');
  });
});
