import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { Notifications } from '../../../../src/modules/notification/schema/notification.schema';
import {
  archiveNotification,
  listNotifications,
  markRead,
  markUnread,
  unarchiveNotification,
} from '../../../../src/modules/notification/controllers/notification.controller';
import { ACCESS_EVENTS } from '../../../../src/modules/notification/registry/access-events';
import { runNoticeWords } from '../../../../src/modules/agent-harness/domain/inbox';

const CHAT = '65f000000000000000000001';
const RUN = 'run-of-the-chat';
const TITLE = 'Quarterly numbers';
const LINK = `/chat/?conversationId=${CHAT}`;
const ids = {
  userId: new mongoose.Types.ObjectId().toString(),
  orgId: new mongoose.Types.ObjectId().toString(),
};

const access = (type: string) => {
  const kind = ACCESS_EVENTS.find((e) => e.type === type)!;
  const data = { subjectId: CHAT, name: TITLE, bucket: 1 };
  return {
    type,
    title: kind.title(data),
    message: kind.message(data),
    dedupeKey: kind.dedupeKey?.(data),
  };
};
const run = (finished: boolean) => {
  const { type, title, message } = runNoticeWords({
    finished,
    cutShort: false,
    chatTitle: TITLE,
  });
  return {
    type,
    title,
    message,
    redirectLink: LINK,
    payload: { conversationId: CHAT, chatTitle: TITLE, runId: RUN, finished },
  };
};

// every kind about a chat the app stores, with what is left of its title and payload
const chatNotices: [
  Record<string, unknown> & { type: string },
  string | undefined,
  object | undefined,
][] = [
  [
    {
      type: 'chatShared',
      title: 'Ann shared a chat with you',
      message: `You can now open "${TITLE}".`,
      redirectLink: LINK,
      payload: {
        conversationId: CHAT,
        chatTitle: TITLE,
        sharedBy: 'u1',
        sharerName: 'Ann',
      },
    },
    'Ann shared a chat with you',
    { sharedBy: 'u1', sharerName: 'Ann' },
  ],
  [run(true), undefined, { finished: true }],
  [run(false), undefined, { finished: false }],
  [
    {
      type: 'AGENT_SCHEDULE_RUN_ENDED',
      title: 'A scheduled run finished',
      message: `"Morning brief": ${TITLE} are up.`,
      redirectLink: LINK,
      payload: {
        scheduleId: 's1',
        scheduleName: 'Morning brief',
        runId: RUN,
        conversationId: CHAT,
        status: 'completed',
        costCapIgnored: true,
        digest: { text: TITLE },
      },
    },
    'A scheduled run finished',
    {
      scheduleId: 's1',
      scheduleName: 'Morning brief',
      status: 'completed',
      costCapIgnored: true,
    },
  ],
  [
    {
      type: 'AGENT_NOTICE',
      title: TITLE,
      payload: { sessionId: CHAT, status: 'completed' },
    },
    undefined,
    { status: 'completed' },
  ],
  ...(['accessRemoved', 'archived', 'unarchived', 'deleted'] as const).map(
    (what): (typeof chatNotices)[number] => {
      const row = access(`sharedChat.${what}`);
      return [row, row.title, undefined];
    },
  ),
];
const other = {
  type: 'collection.shared',
  title: 'A collection was shared with you',
  message: 'You were given access to the collection "Plans".',
  redirectLink: '/collections/?id=1',
  dedupeKey: 'collection.shared:1:1',
  payload: { collectionId: '1' },
};

const stored = (row: Record<string, unknown>) => ({
  _id: new mongoose.Types.ObjectId(),
  ...ids,
  status: 'unread',
  isDeleted: false,
  createdAt: new Date(),
  ...row,
});

const noChatScope: [string, Record<string, unknown>][] = [
  ['notification:read', { isOAuth: true, oauthScopes: ['notification:read'] }],
  ['conversation:chat', { isOAuth: true, oauthScopes: ['conversation:chat'] }],
  ['no scope list', { isOAuth: true }],
];
const chatReaders: [string, Record<string, unknown>][] = [
  ['conversation:read', { isOAuth: true, oauthScopes: ['conversation:read'] }],
  ['a browser session', {}],
];

type Shown = Record<string, unknown>;
type Handler = (req: unknown, res: unknown, next: unknown) => Promise<void>;

async function answer(
  handler: unknown,
  token: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const res = { status: sinon.stub().returnsThis(), json: sinon.stub() };
  const next = sinon.stub();
  const req = {
    user: { ...ids, ...token },
    query: {},
    params: { id: new mongoose.Types.ObjectId().toString() },
  };
  await (handler as Handler)(req, res, next);
  expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
  return res.json.firstCall.args[0] as Record<string, unknown>;
}

async function list(
  rows: Shown[],
  token: Record<string, unknown>,
  context?: unknown,
): Promise<Shown[]> {
  sinon.stub(Notifications, 'find').returns({
    sort: sinon.stub().returnsThis(),
    limit: sinon.stub().returnsThis(),
    lean: sinon.stub().resolves(rows),
  } as never);
  return (await answer(listNotifications(context as never), token))
    .notifications as Shown[];
}

describe('notification controller: what a token without the chat scope sees of a notice about a chat', () => {
  afterEach(() => sinon.restore());

  for (const [name, token] of noChatScope) {
    for (const [row, title, payload] of chatNotices) {
      it(`list, ${name}: ${row.type} keeps what happened, without the chat`, async () => {
        const [shown] = await list([stored(row)], token);
        expect(shown).to.include({ type: row.type, status: 'unread' });
        expect(shown!.title).to.equal(title);
        expect(shown!.payload).to.deep.equal(payload);
        expect(shown).to.not.have.any.keys(
          'message',
          'redirectLink',
          'dedupeKey',
        );
        expect(JSON.stringify(shown))
          .to.not.contain(CHAT)
          .and.not.contain(TITLE)
          .and.not.contain(RUN);
      });
    }

    it(`list, ${name}: a notice about something else is whole`, async () => {
      const [shown] = await list([stored(other)], token);
      expect(shown).to.deep.include(other);
    });
  }

  for (const [name, token] of chatReaders) {
    it(`list, ${name}: every notice is whole`, async () => {
      const rows = [...chatNotices.map(([row]) => row), other];
      const shown = await list(rows.map(stored), token);
      expect(shown).to.have.length(rows.length);
      shown.forEach((s, i) => expect(s).to.deep.include(rows[i]!));
    });
  }

  for (const [name, handler] of Object.entries({
    markRead: markRead(),
    markUnread: markUnread(),
    archiveNotification: archiveNotification(),
    unarchiveNotification: unarchiveNotification(),
  })) {
    it(`${name} answers with the notice in the form the list gives it`, async () => {
      sinon
        .stub(Notifications, 'findOneAndUpdate')
        .returns({ lean: () => Promise.resolve(stored(run(true))) } as never);
      const hidden = (await answer(handler, noChatScope[0]![1]))
        .notification as Shown;
      expect(JSON.stringify(hidden))
        .to.not.contain(CHAT)
        .and.not.contain(TITLE)
        .and.not.contain(RUN);
      const whole = (await answer(handler, {})).notification as Shown;
      expect(whole).to.deep.include(run(true));
    });
  }

  it('a context resolver is not given the chat either, so it cannot add it back', async () => {
    const resolve = sinon.stub().resolves(new Map());
    await list([stored(run(true))], noChatScope[0]![1], { resolve });
    expect(JSON.stringify(resolve.firstCall.args[1]))
      .to.not.contain(CHAT)
      .and.not.contain(TITLE);
  });
});
