import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  newReadable,
  redactConversationFor,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';

/**
 * A memo granted a record before this render; the render asks again. Answer choices under an answer follow that fresh
 * answer, as card options do: a revoked or unchecked record's option is gone, an unchanged grant keeps it.
 */
const appConfig: any = { aiBackend: 'http://ai.invalid', jwtSecret: 'j', scopedJwtSecret: 's' };
const USER = 'a1a1a1a1a1a1a1a1a1a1a1a1';
const ORG = 'c3c3c3c3c3c3c3c3c3c3c3c3';

let acl = new Set<string>();
let fail = false;
const messages = () => [
  { _id: 'u1', messageType: 'user_query', content: 'which policy?', senderId: USER },
  {
    _id: 'b1',
    messageType: 'bot_response',
    content: 'Two match.',
    senderId: USER,
    answerChoices: {
      id: 'blk-1',
      label: 'x',
      options: [
        { id: 'o1', recordId: 'rec-a' },
        { id: 'o2', recordId: 'rec-b' },
      ],
    },
  },
];
const choiceRecords = (conv: any): string[] =>
  (conv.messages.find((m: any) => m._id === 'b1')?.answerChoices?.options ?? []).map((o: any) => o.recordId);
const memo = () => {
  const known = newReadable();
  for (const id of ['rec-a', 'rec-b']) {
    known.asked.add(`i:${id}`);
    known.ids.add(id);
  }
  return known;
};
const render = () =>
  redactConversationFor(
    appConfig,
    { userId: USER, orgId: ORG },
    { _id: 'c1', initiator: USER, messages: messages() } as any,
    { known: memo() },
  );

describe('answer choices follow this render\'s own access check', () => {
  beforeEach(() => {
    fail = false;
    sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok');
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      if (fail) throw new Error('socket hang up');
      const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body;
      const accessible = ((body.recordIds ?? []) as string[]).filter((r) => acl.has(r));
      return { statusCode: 200, data: { accessible, accessibleUrls: [], unmatchedUrls: [], names: {} }, msg: '' } as any;
    });
  });
  afterEach(() => sinon.restore());

  it('drops an option whose record was revoked after the memo granted it', async () => {
    acl = new Set(['rec-a']);
    expect(choiceRecords(await render())).to.deep.equal(['rec-a']);
  });

  it('drops every option when the fresh check fails', async () => {
    acl = new Set(['rec-a', 'rec-b']);
    fail = true;
    expect(choiceRecords(await render())).to.deep.equal([]);
  });

  it('keeps both options when the grant is unchanged', async () => {
    acl = new Set(['rec-a', 'rec-b']);
    expect(choiceRecords(await render())).to.deep.equal(['rec-a', 'rec-b']);
  });
});
