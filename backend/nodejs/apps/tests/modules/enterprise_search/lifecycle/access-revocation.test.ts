import { expect } from 'chai';
import sinon from 'sinon';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import {
  setConversationRepository,
  type ConversationRepository,
} from '../../../../src/libs/repositories/conversation';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';
import {
  ConversationAccessRevoker,
  revokeDeletedConversationAccess,
} from '../../../../src/modules/enterprise_search/lifecycle/access-revocation';
import { carriedAttachments } from '../../../../src/modules/enterprise_search/lifecycle/carried-attachments';

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const CONFIG = { aiBackend: 'http://query', jwtSecret: 'j', scopedJwtSecret: 's' };

describe('conversation access revocation', () => {
  let calls: Array<{ uri: string; method: string; body: any }>;
  let status: number;
  let marked: Array<[string, string, number]>;
  let refs: string[];
  let carried: string[];

  beforeEach(() => {
    calls = [];
    status = 200;
    marked = [];
    refs = ['rec-1', 'rec-2'];
    carried = [];
    sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok');
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body;
      calls.push({ uri: this.uri, method: this.method, body });
      return { statusCode: status, data: {} } as never;
    });
    setConversationRepository({
      listSessionAttachmentRefs: async () => refs.map((recordId) => ({ recordId })),
      listCarriedAttachments: async (_org: string, ids: string[], except?: string) =>
        except === 'c1' ? ids.filter((id) => carried.includes(id)) : ids,
      markAccessRevoked: async (orgId: string, id: string, at: number) => {
        marked.push([orgId, id, at]);
      },
    } as unknown as ConversationRepository);
  });
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  const target = (shared: string[]) => ({ orgId: ORG, id: 'c1', ownerId: 'owner', sharedWithUserIds: shared });

  it('revokes the sharees on attachments and artifacts as the owner', async () => {
    const ok = await new ConversationAccessRevoker(() => CONFIG).revoke(target(['u1', 'u1', 'owner', 'u2']));
    expect(ok).to.equal(true);
    expect(calls.map((c) => c.uri)).to.deep.equal([
      'http://query/api/v1/chat/attachments/permissions',
      'http://query/api/v1/chat/artifacts/permissions',
    ]);
    expect(calls[0]!.body).to.deep.equal({ userIds: ['u1', 'u2'], recordIds: ['rec-1', 'rec-2'], allReaders: true });
    expect(calls[1]!.body).to.deep.equal({ conversationId: 'c1', userIds: ['u1', 'u2'], allReaders: true });
    const scoped = (AuthTokenService.prototype.generateScopedToken as sinon.SinonStub).firstCall.args[0];
    expect(scoped).to.deep.include({ userId: 'owner', orgId: ORG });
  });

  it('revokes the viewers of an unshared chat too (project members), and skips attachments when none were sent', async () => {
    expect(await new ConversationAccessRevoker(() => CONFIG).revoke(target([]))).to.equal(true);
    expect(calls.map((c) => c.body.allReaders)).to.deep.equal([true, true]);
    expect(calls[0]!.body.userIds).to.deep.equal([]);
    calls = [];
    refs = [];
    expect(await new ConversationAccessRevoker(() => CONFIG).revoke(target(['u1']))).to.equal(true);
    expect(calls.map((c) => c.uri)).to.deep.equal(['http://query/api/v1/chat/artifacts/permissions']);
  });

  it('N1: revokes the grants on an attachment the owner’s fork still carries; the owner is never named', async () => {
    carried = ['rec-1', 'rec-2'];
    expect(await new ConversationAccessRevoker(() => CONFIG).revoke(target(['u2', 'owner']))).to.equal(true);
    expect(calls[0]!.uri).to.equal('http://query/api/v1/chat/attachments/permissions');
    expect(calls[0]!.body).to.deep.equal({ userIds: ['u2'], recordIds: ['rec-1', 'rec-2'], allReaders: true });
    const scoped = (AuthTokenService.prototype.generateScopedToken as sinon.SinonStub).firstCall.args[0];
    expect(scoped).to.deep.include({ userId: 'owner' });
  });

  it('reports a refused or failed call so it is tried again', async () => {
    status = 503;
    expect(await new ConversationAccessRevoker(() => CONFIG).revoke(target(['u1']))).to.equal(false);
  });

  it('after a delete records the revocation, and only when it went through', async () => {
    const session = { _id: 'c1', orgId: ORG, userId: 'owner', sharedWith: [{ userId: 'u1' }] };
    expect(await revokeDeletedConversationAccess(CONFIG, session, () => 42)).to.equal(true);
    expect(marked).to.deep.equal([[ORG, 'c1', 42]]);
    status = 500;
    marked = [];
    expect(await revokeDeletedConversationAccess(CONFIG, session, () => 43)).to.equal(false);
    expect(marked).to.deep.equal([]);
  });

  it('never throws on a delete', async () => {
    setConversationRepository({
      listSessionAttachmentRefs: async () => {
        throw new Error('store down');
      },
    } as unknown as ConversationRepository);
    const session = { _id: 'c1', orgId: ORG, userId: 'owner', sharedWith: [{ userId: 'u1' }] };
    expect(await revokeDeletedConversationAccess(CONFIG, session)).to.equal(false);
  });
});

describe('carried attachments route', () => {
  let asked: unknown[];
  let askedLive: unknown[];
  beforeEach(() => {
    asked = [];
    askedLive = [];
    setConversationRepository({
      listCarriedAttachments: async (
        orgId: string,
        ids: string[],
        except?: string,
        opts?: { liveOnly?: boolean; ownerOf?: Map<string, string> },
      ) => {
        if (opts?.liveOnly) {
          askedLive.push([orgId, ids, except, opts.ownerOf]);
          return ids.filter((id) => id !== 'gone');
        }
        asked.push([orgId, ids, except, [...(opts?.ownerOf ?? [])]]);
        return ids.filter((id) => id !== 'loose');
      },
    } as unknown as ConversationRepository);
  });
  afterEach(() => setConversationRepository());

  const run = async (body: unknown, tokenPayload: unknown = { orgId: ORG }) => {
    const res: any = { statusCode: 0, payload: undefined };
    res.status = (s: number) => {
      res.statusCode = s;
      return res;
    };
    res.json = (p: unknown) => {
      res.payload = p;
      return res;
    };
    let error: unknown;
    await carriedAttachments({ body, tokenPayload } as never, res, (e?: unknown) => {
      error = e;
    });
    return { res, error };
  };

  it('answers which ids a message of the token org carries', async () => {
    const { res, error } = await run({ recordIds: ['a', 'loose'] });
    expect(error).to.equal(undefined);
    expect(res.payload).to.deep.equal({ carried: ['a'], deletedOnly: [] });
    expect(asked).to.deep.equal([[ORG, ['a', 'loose'], undefined, []]]);
  });

  it('says which of them only deleted chats carry; any live message that names one keeps it', async () => {
    const { res } = await run({ recordIds: ['a', 'gone', 'loose'], uploaders: { gone: 'user-a' } });
    expect(res.payload).to.deep.equal({ carried: ['a', 'gone'], deletedOnly: ['gone'] });
    expect(askedLive).to.deep.equal([[ORG, ['a', 'gone'], undefined, undefined]]);
  });

  it('asks nothing more when no message carries any', async () => {
    const { res } = await run({ recordIds: ['loose'] });
    expect(res.payload).to.deep.equal({ carried: [], deletedOnly: [] });
    expect(askedLive).to.deep.equal([]);
  });

  it('asks with the uploaders it is told', async () => {
    const { error } = await run({ recordIds: ['a', 'b'], uploaders: { a: 'user-a' } });
    expect(error).to.equal(undefined);
    expect(asked).to.deep.equal([[ORG, ['a', 'b'], undefined, [['a', 'user-a']]]]);
  });

  it('refuses a token without an org, an empty or oversized list, and unknown fields', async () => {
    for (const [body, payload] of [
      [{ recordIds: ['a'] }, {}],
      [{ recordIds: [] }, { orgId: ORG }],
      [{ recordIds: Array.from({ length: 201 }, (_, i) => `r${i}`) }, { orgId: ORG }],
      [{ recordIds: ['a'], orgId: 'other' }, { orgId: ORG }],
      [{ recordIds: ['a'], uploaders: { a: '' } }, { orgId: ORG }],
    ] as const) {
      const { error } = await run(body, payload);
      expect(error).to.be.instanceOf(Error);
    }
    expect(asked).to.have.length(0);
  });
});
