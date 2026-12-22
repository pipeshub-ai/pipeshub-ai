import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import {
  FakeAIBackend,
  InMemoryChatStore,
} from '../controller/chat-test-harness';
import {
  configureVisibility,
  resetVisibility,
} from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import {
  historyForModel,
  newReadable,
  redactConversationFor,
  redactMessagesFor,
  viewerOf,
  type RedactOptions,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker';
import { registerUpstreams } from '../../../../src/libs/http/upstream-call';
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config';

/**
 * Deleting a cited file does not take back the answer from the person who asked: it stays, and its citation says
 * "Source deleted". A source that is only closed to them, another reader, and the history sent to the model are
 * judged as before.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const ROOM = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const ASKER = 'd00000000000000000000001';
const OTHER = 'c00000000000000000000002';
const DELETED = 'rec-deleted';
const CLOSED = 'rec-closed';
const LOST = { redacted: true, reason: 'no_longer_accessible' };
const TEXT = 'Hotels are capped at 180 EUR a night [1].';
const appConfig: any = undefined;

const known = () => {
  const readable = newReadable();
  for (const id of [DELETED, CLOSED]) readable.asked.add(`i:${id}`);
  readable.deleted?.add(DELETED);
  return readable;
};
const ownerOf = (m: ViewerMessage): string | undefined =>
  (m as { authorUserId?: string }).authorUserId ??
  (m as { requestedBy?: string }).requestedBy;
const citing = (...ids: string[]) =>
  ids.map((recordId) => ({ citationData: { metadata: { recordId } } }));
const rows = (
  cited: string[],
  asked: Record<string, unknown> = {},
): ViewerMessage[] =>
  [
    {
      _id: 'q1',
      sessionId: ROOM,
      seq: 1,
      messageType: 'user_query',
      content: 'What is the hotel cap?',
      authorUserId: ASKER,
      ...asked,
    },
    {
      _id: 'a2',
      sessionId: ROOM,
      seq: 2,
      messageType: 'bot_response',
      content: TEXT,
      requestedBy: ASKER,
      citations: citing(...cited),
    },
  ] as unknown as ViewerMessage[];
const read = async (
  messages: ViewerMessage[],
  viewer = ASKER,
  opts: Partial<RedactOptions<ViewerMessage>> = { askerKeepsDeleted: true },
) =>
  (
    await redactMessagesFor(
      appConfig,
      viewerOf(viewer, ORG),
      messages,
      ownerOf,
      { known: known(), ...opts },
    )
  )[1] as ViewerMessage & { answerHidden?: unknown };

describe('an answer whose cited source was deleted', () => {
  it('stays for the person who asked', async () => {
    const shown = await read(rows([DELETED]));

    expect(shown.answerHidden).to.equal(undefined);
    expect(shown.content).to.equal(TEXT);
  });

  it("keeps none of the deleted source's text: its passage, name and the turn's tool results go, as cleanup leaves them", async () => {
    const OPEN = 'rec-open';
    const messages = rows([]);
    Object.assign(messages[1] as object, {
      citations: [
        {
          citationData: {
            content: 'Hotels: 180 EUR.',
            chunkIndex: 1,
            metadata: {
              recordId: DELETED,
              recordName: 'policy.md',
              blockText: 'Hotels',
            },
          },
        },
        {
          citationData: {
            content: 'Trains: 2nd class.',
            chunkIndex: 2,
            metadata: { recordId: OPEN, recordName: 'trains.md' },
          },
        },
      ],
      parts: [
        {
          type: 'tool',
          resultPreview: 'Hotels: 180 EUR.',
          resultSummary: 'policy.md',
        },
        { type: 'text', text: TEXT },
      ],
      referenceData: [
        {
          recordId: DELETED,
          name: 'policy.md',
          webUrl: 'https://drive.test/policy.md',
        },
        { recordId: OPEN, name: 'trains.md' },
        {
          id: 'vendor-17',
          name: 'policy (shared link)',
          webUrl: 'https://drive.test/s/abc',
        },
      ],
    });
    const readable = known();
    readable.asked.add(`i:${OPEN}`);
    readable.ids.add(OPEN);
    // A deleted record's address matches no stored record: the check reports it as a plain web address.
    readable.unmatched.add('https://drive.test/s/abc');
    const shown = (
      await redactMessagesFor(
        appConfig,
        viewerOf(ASKER, ORG),
        messages,
        ownerOf,
        {
          known: readable,
          askerKeepsDeleted: true,
        },
      )
    )[1] as unknown as {
      answerHidden?: unknown;
      content?: string;
      citations: [
        { citationData: Record<string, any> },
        { citationData: Record<string, any> },
      ];
      parts: Array<Record<string, unknown>>;
      referenceData: Array<Record<string, unknown>>;
    };

    expect(shown.answerHidden).to.equal(undefined);
    expect(shown.content).to.equal(TEXT);
    const [{ citationData: gone }, { citationData: kept }] = shown.citations;
    expect(gone.content).to.equal('');
    expect(gone.chunkIndex).to.equal(1);
    expect(gone.metadata).to.include({
      recordId: DELETED,
      recordName: '',
      recordDeleted: true,
    });
    expect(gone.metadata).to.not.have.property('blockText');
    expect(kept.content).to.equal('Trains: 2nd class.');
    expect(kept.metadata.recordName).to.equal('trains.md');
    expect(shown.parts[0]).to.deep.equal({ type: 'tool' });
    expect(shown.parts[1]).to.deep.equal({ type: 'text', text: TEXT });
    expect(shown.referenceData).to.deep.equal([
      { recordId: OPEN, name: 'trains.md' },
    ]);
  });

  it("leaves a readable answer's tool results alone when the answer beside it is still hidden", async () => {
    const messages = [
      ...rows([DELETED, CLOSED]),
      {
        _id: 'a3',
        sessionId: ROOM,
        seq: 3,
        messageType: 'bot_response',
        content: 'Trains are 2nd class.',
        requestedBy: ASKER,
        parts: [{ type: 'tool', resultPreview: 'Trains: 2nd class.' }],
      },
    ] as unknown as ViewerMessage[];
    const out = (await redactMessagesFor(
      appConfig,
      viewerOf(ASKER, ORG),
      messages,
      ownerOf,
      {
        known: known(),
        askerKeepsDeleted: true,
      },
    )) as unknown as [
      unknown,
      { answerHidden?: unknown },
      { answerHidden?: unknown; parts?: unknown },
    ];

    expect(out[1].answerHidden).to.deep.equal(LOST);
    expect(out[2].answerHidden).to.equal(undefined);
    expect(out[2].parts).to.deep.equal([
      { type: 'tool', resultPreview: 'Trains: 2nd class.' },
    ]);
  });

  it('stays when the deleted file was attached to the question', async () => {
    const shown = await read(
      rows([], {
        attachments: [{ recordId: DELETED, recordName: 'policy.md' }],
      }),
    );

    expect(shown.answerHidden).to.equal(undefined);
  });

  it('is hidden from them when another source is closed to them', async () => {
    expect((await read(rows([DELETED, CLOSED]))).answerHidden).to.deep.equal(
      LOST,
    );
  });

  it('is hidden when its source exists and is closed to them', async () => {
    expect((await read(rows([CLOSED]))).answerHidden).to.deep.equal(LOST);
  });

  it('is hidden from another reader', async () => {
    expect((await read(rows([DELETED]), OTHER)).answerHidden).to.deep.equal(
      LOST,
    );
  });

  it('is hidden where the caller does not display a chat', async () => {
    expect((await read(rows([DELETED]), ASKER, {})).answerHidden).to.deep.equal(
      LOST,
    );
  });

  it('is not sent to the model', async () => {
    const out = await historyForModel(
      appConfig,
      viewerOf(ASKER, ORG),
      rows([DELETED]),
      known(),
    );

    expect((out[1] as { answerHidden?: unknown }).answerHidden).to.deep.equal(
      LOST,
    );
  });
});

describe('the same answer in its conversation (redactConversationFor)', () => {
  const ai = {
    aiBackend: 'http://ai.test',
    iamBackend: 'http://iam.test',
    jwtSecret: 'test-jwt-secret',
    scopedJwtSecret: 'test-scoped-secret',
  } as never;
  const ASKER_ID = new Types.ObjectId().toHexString();
  const ORG_ID = new Types.ObjectId().toHexString();

  beforeEach(() => {
    configureVisibility({
      switchAt: async () => undefined,
      labelRule: async () => true,
      closures: undefined,
    });
    accessCheckBreakers.reset();
    registerAppUpstreams(ai);
  });
  afterEach(() => {
    sinon.restore();
    resetVisibility();
    registerUpstreams({});
  });

  const open = async (deleted: string[]) => {
    const store = new InMemoryChatStore();
    store.install();
    const backend = new FakeAIBackend();
    backend.install();
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, () => ({
      status: 200,
      body: { accessible: [], deleted, accessibleUrls: [], unmatchedUrls: [] },
    }));
    const session = store.addSession({
      orgId: ORG_ID,
      userId: ASKER_ID,
      initiator: ASKER_ID,
      isShared: false,
      sharedWith: [],
      aclVersion: 0,
    });
    store.addMessage(session, {
      messageType: 'user_query',
      content: 'What is the hotel cap?',
      authorUserId: ASKER_ID,
      attachments: [{ recordId: DELETED, recordName: 'policy.md' }],
    });
    const written = store.addMessage(session, {
      messageType: 'bot_response',
      content: TEXT,
      requestedBy: ASKER_ID,
    });
    const out = await redactConversationFor(ai, viewerOf(ASKER_ID, ORG_ID), {
      ...(session.toObject() as object),
      messages: store.messagesOf(session._id),
    } as never);
    return (out as { messages: Array<Record<string, unknown>> }).messages.find(
      (m) => String(m._id) === String(written._id),
    );
  };

  it('is shown to its asker once the access check says the source was deleted', async () => {
    const shown = await open([DELETED]);

    expect(shown).to.not.have.property('answerHidden');
    expect(shown?.content).to.equal(TEXT);
  });

  it('is hidden when the access check only says they cannot open it', async () => {
    expect((await open([]))?.answerHidden).to.deep.equal(LOST);
  });
});
