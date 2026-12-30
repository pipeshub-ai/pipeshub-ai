import 'reflect-metadata';
import { expect } from 'chai';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import jwt from 'jsonwebtoken';
import { addUpstreams } from '../../../../src/libs/http/upstream-call';
import { ConflictError, ServiceUnavailableError } from '../../../../src/libs/errors/http.errors';
import { setOrgRepository, type OrgRepository } from '../../../../src/libs/repositories/org';
import { setUserRepository, type UserRepository } from '../../../../src/libs/repositories/user';
import { CLOSE_BATCH, closeAfterReturn, closeBeforeReturn } from '../../../../src/modules/user_management/services/account-return.service';

const SECRET = 'scoped-secret-for-the-close-test-0123456789';

/** `closeBeforeReturn` against a real HTTP server in the connectors service's place. */
describe('closeBeforeReturn', () => {
  let calls: Array<{ url: string; method: string; body: unknown; claims: jwt.JwtPayload }>;
  let answer: number | 'drop';
  let server: http.Server;
  let had: boolean | null | Error;
  let due: Array<{ id: string; life: string }>;
  let noted: unknown[];
  let noteAnswer: boolean;
  const config = () => ({ connectorBackend: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, scopedJwtSecret: SECRET });
  const failure = async (p: Promise<unknown>): Promise<unknown> => p.then(() => undefined, (e: unknown) => e);

  beforeEach(async () => {
    calls = [];
    answer = 200;
    had = true;
    due = [{ id: 'u1', life: 'l1' }];
    noted = [];
    noteAnswer = true;
    server = http.createServer((req, res) => {
      const parts: Buffer[] = [];
      req.on('data', (d: Buffer) => parts.push(d));
      req.on('end', () => {
        calls.push({
          url: req.url!,
          method: req.method!,
          body: JSON.parse(Buffer.concat(parts).toString()),
          claims: jwt.verify(req.headers.authorization!.replace('Bearer ', ''), SECRET) as jwt.JwtPayload,
        });
        if (answer === 'drop') return void req.socket.destroy();
        res.writeHead(answer, { 'content-type': 'application/json' }).end('{"closed":1}');
      });
    });
    await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
    addUpstreams({ connectors: [config().connectorBackend] });
    setUserRepository({
      prepareReturn: async () => due,
      noteClosed: async (org: string, accounts: unknown) => {
        noted.push([org, accounts]);
        return noteAnswer;
      },
    } as unknown as UserRepository);
    setOrgRepository({
      hadCustomSource: async () => {
        if (had instanceof Error) throw had;
        return had;
      },
    } as unknown as OrgRepository);
  });
  afterEach(async () => {
    setUserRepository();
    setOrgRepository();
    await new Promise((r) => server.close(r));
  });

  it('closes the accounts with a token of the organisation only, then notes it', async () => {
    await closeBeforeReturn(config(), 'org-1', ['u1', 'u2']);
    expect(calls).to.have.length(1);
    expect(calls[0]).to.deep.include({ url: '/api/v1/entity/internal/push-door/close', method: 'POST', body: { userIds: ['u1'] } });
    expect(calls[0]!.claims).to.deep.include({ orgId: 'org-1', scopes: ['push_door:close'] });
    expect(calls[0]!.claims).to.not.have.property('userId');
    expect(noted).to.deep.equal([['org-1', due]]);
  });

  it('an organisation that never had a custom source makes no call, and the accounts may come back', async () => {
    had = false;
    await closeBeforeReturn(config(), 'org-1', ['u1']);
    expect(calls).to.deep.equal([]);
    expect(noted).to.have.length(1);
  });

  it('an organisation without a mark is asked, and an account stays off while the graph cannot answer', async () => {
    had = null;
    await closeBeforeReturn(config(), 'org-1', ['u1']);
    expect([calls.length, noted.length]).to.deep.equal([1, 1]);
    answer = 503;
    expect(await failure(closeBeforeReturn(config(), 'org-1', ['u1']))).to.be.instanceOf(ServiceUnavailableError);
    expect(noted).to.have.length(1);
  }).timeout(20_000);

  it('accounts closed already, or never switched on, need nothing', async () => {
    due = [];
    await closeBeforeReturn(config(), 'org-1', ['u1']);
    expect([calls, noted]).to.deep.equal([[], []]);
  });

  it('answers 503 and notes nothing when the graph was not closed, whatever went wrong', async () => {
    for (const status of [400, 401, 403, 404, 500, 503, 'drop'] as const) {
      answer = status;
      calls = [];
      const error = await failure(closeBeforeReturn(config(), 'org-1', ['u1']));
      expect(error, String(status)).to.be.instanceOf(ServiceUnavailableError);
      expect((error as ServiceUnavailableError).statusCode).to.equal(503);
      expect(calls, String(status)).to.not.be.empty;
    }
    had = new Error('no database');
    expect(await failure(closeBeforeReturn(config(), 'org-1', ['u1']))).to.be.instanceOf(ServiceUnavailableError);
    expect(noted).to.deep.equal([]);
  }).timeout(60_000);

  it('says why, and notes nothing, where custom sources are not offered and the organisation has one', async () => {
    answer = 409;
    const error = (await failure(closeBeforeReturn(config(), 'org-1', ['u1']))) as ConflictError;
    expect(error).to.be.instanceOf(ConflictError);
    expect(error.statusCode).to.equal(409);
    expect(error.message).to.equal('Custom sources are not supported on ArangoDB yet. Delete the custom source, then turn the account back on.');
    expect(noted).to.deep.equal([]);
    // What brought somebody back without the step is tried again, and is not noted either.
    setUserRepository({
      backWithoutClose: async () => due,
      noteClosedAfterReturn: async () => { throw new Error('noted'); },
    } as unknown as UserRepository);
    expect(await failure(closeAfterReturn(config(), 'org-1'))).to.be.instanceOf(ConflictError);
  }).timeout(20_000);

  it('answers 503 when an account was removed again meanwhile', async () => {
    noteAnswer = false;
    expect(await failure(closeBeforeReturn(config(), 'org-1', ['u1']))).to.be.instanceOf(ServiceUnavailableError);
  });

  it('asks in batches the route accepts', async () => {
    due = Array.from({ length: CLOSE_BATCH + 1 }, (_, i) => ({ id: `u${i}`, life: 'l' }));
    await closeBeforeReturn(config(), 'org-1', due.map((d) => d.id));
    expect(calls.map((c) => (c.body as { userIds: string[] }).userIds.length)).to.deep.equal([CLOSE_BATCH, 1]);
  });

  it('closes people who are on already in groups, and notes each group only after the graph answered', async () => {
    const back = Array.from({ length: CLOSE_BATCH + 1 }, (_, i) => ({ id: `u${String(i).padStart(4, '0')}`, life: `l${i}` }));
    let notes: number[] = [];
    setUserRepository({
      backWithoutClose: async (_org: string, after: string | null, limit: number) => back.filter((a) => after === null || a.id > after).slice(0, limit),
      noteClosedAfterReturn: async (_org: string, accounts: unknown[]) => { notes.push(accounts.length); return accounts.length; },
    } as unknown as UserRepository);
    expect(await closeAfterReturn(config(), 'org-1')).to.equal(CLOSE_BATCH + 1);
    expect([notes, calls.length]).to.deep.equal([[CLOSE_BATCH, 1], 2]);
    [notes, answer] = [[], 503];
    expect(await failure(closeAfterReturn(config(), 'org-1'))).to.be.instanceOf(Error);
    expect(notes).to.deep.equal([]);
  });
});
