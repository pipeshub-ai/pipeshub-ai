import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import jwt from 'jsonwebtoken';
import type { AddressInfo } from 'node:net';
import type { Server } from 'node:http';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import { setUsedAddressRepository } from '../../../../src/libs/repositories/used-address';
import { setActivityRepository } from '../../../../src/libs/repositories/activity';
import { setOrgRepository } from '../../../../src/libs/repositories/org';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import type { AddressHolder } from '../../../../src/libs/repositories/user/push-hold';
import { endFirstPass } from '../../../../src/modules/user_management/services/older-changes.service';
import { createUserRouter } from '../../../../src/modules/user_management/routes/users.routes';

const SECRET = 'scoped-secret-for-the-address-test-0123456789';
const ORG = '64b7f0c2a1b2c3d4e5f60718';

/** An administrator's confirmation of a held account, over HTTP through the real router and token check. */
describe('POST /internal/push-holds', () => {
  let server: Server;
  let calls: string[];
  let holders: AddressHolder[];
  let used: string[];
  let settle: () => void;
  let race: () => void;
  let had: boolean | null;
  let noteFails: boolean;
  let changes: Array<{ id: string; userId?: string; back: boolean; at: Date }>;
  const holder = (address: string, more: Partial<AddressHolder> = {}): AddressHolder => ({
    address, accountId: `id-${address}`, hold: null, life: null, switchedOff: false, ...more,
  });

  beforeEach(async () => {
    [calls, holders, used, settle] = [[], [], [], () => undefined];
    race = () => undefined;
    setUserRepository({
      givenUpAmong: async (org: string, asked: string[]) => asked.filter((a) => org === ORG && a === 'removed@example.com'),
      findHolders: async (org: string, asked: string[]) => {
        calls.push(`holders ${org} ${asked.join()}`);
        return holders.filter((h) => org === ORG && asked.includes(h.address)).map((h) => ({ ...h }));
      },
      listFieldsByIds: async (ids: string[]) => ids.filter((id) => !id.startsWith('gone')).map((_id) => ({ _id, orgId: ORG })),
      settleHolds: async (org: string, ids: string[]) => {
        calls.push(`settle ${org} ${ids.join()}`);
        settle();
      },
      // As the stores do it: only the account, address and life that were read.
      liftHold: async (org: string, id: string, address: string, life: string | null) => {
        calls.push(`lift ${org} ${id}`);
        race();
        const h = holders.find((x) => x.accountId === id && x.address === address.toLowerCase());
        if (org !== ORG || !h || h.hold !== 'full' || h.life !== life || h.switchedOff) return false;
        h.hold = null;
        return true;
      },
    } as never);
    [had, noteFails, changes] = [true, false, []];
    setActivityRepository({
      openChanges: async (org: string, after: string | null) => (org === ORG ? changes.filter((c) => after === null || c.id > after) : []),
      deleteByIds: async (_org: string, ids: string[]) => { changes = changes.filter((c) => !ids.includes(c.id)); return ids.length; },
      noteChangesSettled: async (org: string, ids: string[]) => {
        calls.push(`settled ${org} ${ids.join()}`);
        changes = changes.filter((c) => !ids.includes(c.id));
      },
    } as never);
    setOrgRepository({
      hadCustomSource: async () => had,
      noteCustomSource: async (org: string) => {
        calls.push(`note ${org}`);
        if (noteFails) throw new Error('no database');
        had = true;
      },
    } as never);
    setUsedAddressRepository({
      usedAmong: async (org: string, asked: string[]) => {
        calls.push(`used ${org} ${asked.join()}`);
        return asked.filter((a) => used.includes(a));
      },
      noteHolders: async (org: string, holders: Map<string, string>) => {
        calls.push(`mine ${org} ${[...holders].map((h) => h.join('=')).join()}`);
      },
    } as never);
    const container = new Container();
    const logger = { warn() {}, error() {}, info() {}, debug() {} };
    container.bind('Logger').toConstantValue(logger);
    container.bind('AppConfig').toConstantValue({});
    container.bind('AuthMiddleware').toConstantValue(
      new AuthMiddleware(logger as never, new AuthTokenService('session-secret-0123456789012345678', SECRET)),
    );
    const app = express();
    app.use(express.json());
    app.use('/api/v1/users', createUserRouter(container));
    app.use(ErrorMiddleware.handleError());
    server = await new Promise<Server>((done) => {
      const s = app.listen(0, '127.0.0.1', () => done(s));
    });
  });

  afterEach(async () => {
    setUserRepository();
    setUsedAddressRepository();
    setOrgRepository();
    setActivityRepository();
    endFirstPass();
    await new Promise((done) => server.close(done));
  });

  const post = async (path: string, body: unknown, claims: Record<string, unknown>) => {
    const res = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/users/internal/${path}`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: `Bearer ${jwt.sign(claims, SECRET, { expiresIn: '1m' })}` },
      body: JSON.stringify(body),
    });
    return { status: res.status, body: (await res.json()) as Record<string, unknown> };
  };
  const READ = { orgId: ORG, scopes: ['push_address:read'] };
  const CONFIRM = { orgId: ORG, scopes: ['push_hold:confirm'] };
  const list = async (addresses: string[]) =>
    (await post('push-holds', { addresses }, READ)).body.holds as Array<{ address: string; seen: string }>;
  const confirm = async (address: string, seen: string, claims: Record<string, unknown> = CONFIRM) =>
    post('push-holds/confirm', { address, seen, confirmedBy: 'admin-1' }, claims);
  const dana = () => holder('dana@example.com', { hold: 'full', life: 'l1' });
  const REFUSED = { accountId: null, lifted: false };

  it('lists only the accounts an administrator can confirm, as they were asked', async () => {
    holders = [
      dana(),
      holder('off@example.com', { hold: 'full', life: 'l2', switchedOff: true }),
      holder('moved@example.com', { hold: 'directory-moved:scim:7', switchedOff: true }),
      holder('never@example.com', { hold: 'unchecked', switchedOff: true }),
      holder('free@example.com'),
      // On, and held or not by something a confirmation does not end.
      holder('same@example.com', { hold: 'directory:scim:8' }),
      holder('looked@example.com', { hold: 'unchecked' }),
    ];
    const found = await list(['DANA@example.com', 'off@example.com', 'moved@example.com', 'never@example.com', 'free@example.com', 'same@example.com', 'looked@example.com', 'nobody@example.com']);
    expect(found.map((h) => h.address)).to.deep.equal(['DANA@example.com']);
    expect(found[0]!.seen).to.be.a('string').and.not.include('l1');
  });

  it('lifts the hold that was seen, and answers the account again without lifting', async () => {
    holders = [dana()];
    const { seen } = (await list(['dana@example.com']))[0]!;
    expect((await confirm('Dana@example.com', seen)).body).to.deep.equal({ accountId: 'id-dana@example.com', lifted: true });
    expect(holders[0]!.hold).to.equal(null);
    expect((await confirm('dana@example.com', seen)).body).to.deep.equal({ accountId: 'id-dana@example.com', lifted: false });
    expect(calls.filter((c) => c.startsWith('lift'))).to.have.length(1);
  });

  it('refuses at one address what was seen at another of the same account', async () => {
    const eve = (address: string) => holder(address, { accountId: 'id-eve', hold: 'full', life: null });
    holders = [eve('dana@example.com')];
    const { seen } = (await list(['dana@example.com']))[0]!;
    holders = [eve('finance@example.com')];
    expect((await confirm('finance@example.com', seen)).body).to.deep.equal(REFUSED);
    expect(holders[0]!.hold).to.equal('full');
  });

  it('refuses once the account was removed, has a new life, is switched off, or the address is another account', async () => {
    holders = [dana()];
    const { seen } = (await list(['dana@example.com']))[0]!;
    for (const now of [
      [],
      [holder('dana@example.com', { hold: 'full', life: 'l2' })],
      [holder('dana@example.com', { hold: 'full', life: 'l1', switchedOff: true })],
      [holder('dana@example.com', { hold: 'full', life: 'l1', accountId: 'id-next' })],
      // Taken off hold in another life: not what was seen either.
      [holder('dana@example.com', { life: 'l2' })],
    ]) {
      holders = now;
      expect((await confirm('dana@example.com', seen)).body).to.deep.equal(REFUSED);
    }
    // The account that was seen, still on hold: only its look-up was pending, so it is to be confirmed again.
    holders = [holder('dana@example.com', { hold: 'unchecked', life: 'l1' })];
    expect((await confirm('dana@example.com', seen)).body).to.deep.equal({ ...REFUSED, checking: true });
    expect(calls.filter((c) => c.startsWith('lift'))).to.deep.equal([]);

    holders = [dana()];
    expect((await confirm('dana@example.com', seen)).body).to.deep.equal({ accountId: 'id-dana@example.com', lifted: true });
  });

  it('two administrators at once: one lifts, both get the account; a removal in between wins', async () => {
    holders = [dana()];
    const { seen } = (await list(['dana@example.com']))[0]!;
    const both = await Promise.all([confirm('dana@example.com', seen), confirm('dana@example.com', seen)]);
    expect(both.map((r) => r.body.lifted).sort()).to.deep.equal([false, true]);
    expect(both.map((r) => r.body.accountId)).to.deep.equal(['id-dana@example.com', 'id-dana@example.com']);

    holders = [dana()];
    race = () => {
      holders[0]!.life = 'l2';
    };
    expect((await confirm('dana@example.com', seen)).body).to.deep.equal(REFUSED);
    expect(holders[0]!.hold).to.equal('full');
  });

  it('knows nothing of another organisation: an address there answers like an unknown one', async () => {
    holders = [dana()];
    const { seen } = (await list(['dana@example.com']))[0]!;
    const theirs = { orgId: '64b7f0c2a1b2c3d4e5f60799', scopes: ['push_hold:confirm'] };
    expect((await confirm('dana@example.com', seen, theirs)).body).to.deep.equal(REFUSED);
    expect((await confirm('nobody@example.com', seen)).body).to.deep.equal(REFUSED);
    expect(holders[0]!.hold).to.equal('full');
  });

  it('answers each route only to its own scope, with an org and a strict body', async () => {
    holders = [dana()];
    const ok = { address: 'dana@example.com', seen: 'x', confirmedBy: 'a' };
    for (const claims of [READ, { orgId: ORG, scopes: ['user:lookup'] }, { scopes: ['push_hold:confirm'] }])
      expect((await post('push-holds/confirm', ok, claims)).status, JSON.stringify(claims)).to.be.within(400, 403);
    expect((await post('push-holds', { addresses: ['dana@example.com'] }, CONFIRM)).status).to.be.within(400, 403);
    for (const body of [{}, { ...ok, orgId: ORG }, { ...ok, seen: '' }, { address: ok.address, seen: 'x' }])
      expect((await post('push-holds/confirm', body, CONFIRM)).status, JSON.stringify(body)).to.equal(400);
    expect(calls).to.deep.equal([]);
  });

  it('an account that is still being closed is not confirmed, and the answer says so', async () => {
    holders = [dana()];
    const seen = (await list(['dana@example.com']))[0]!.seen;
    // The store lifts no hold while the graph is not closed for the life.
    race = () => { holders[0]!.life = 'l2'; };
    const lift = async () => (await confirm('dana@example.com', seen)).body;
    expect(await lift(), 'another life: listed again').to.deep.equal(REFUSED);
    holders = [dana()];
    let life = 'l1';
    race = () => { life = holders[0]!.life!; holders[0]!.life = 'closing'; queueMicrotask(() => { holders[0]!.life = life; }); };
    expect(await lift()).to.deep.equal({ ...REFUSED, checking: true });
    [holders, race, calls] = [[dana()], () => undefined, []];
    changes = [{ id: '1', userId: 'id-dana@example.com', back: false, at: new Date() }];
    expect(await lift()).to.deep.equal({ ...REFUSED, checking: true });
    expect(calls.filter((c) => c.startsWith('lift'))).to.deep.equal([]);
    changes = [];
    expect(await lift()).to.deep.equal({ accountId: 'id-dana@example.com', lifted: true });
  });
});
