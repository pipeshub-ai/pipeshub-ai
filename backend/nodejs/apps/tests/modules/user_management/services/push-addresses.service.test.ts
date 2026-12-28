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
import { endFirstPass, noteLooked, startFirstPass, takeAsked } from '../../../../src/modules/user_management/services/older-changes.service';
import { createUserRouter } from '../../../../src/modules/user_management/routes/users.routes';
import { ADDRESS_BATCH } from '../../../../src/modules/user_management/services/push-addresses.service';

const SECRET = 'scoped-secret-for-the-address-test-0123456789';
const ORG = '64b7f0c2a1b2c3d4e5f60718';

/** The question of the connectors service, over HTTP through the real router and token check. */
describe('POST /internal/push-addresses', () => {
  let server: Server;
  let calls: string[];
  let holders: AddressHolder[];
  let used: string[];
  let settle: () => void;
  let had: boolean | null;
  let noteFails: boolean;
  let changes: Array<{ id: string; userId?: string; back: boolean; at: Date }>;
  const holder = (address: string, more: Partial<AddressHolder> = {}): AddressHolder => ({
    address, accountId: `id-${address}`, hold: null, life: null, switchedOff: false, ...more,
  });

  beforeEach(async () => {
    [calls, holders, used, settle] = [[], [], [], () => undefined];
    setUserRepository({
      givenUpAmong: async (org: string, asked: string[]) => asked.filter((a) => org === ORG && a === 'removed@example.com'),
      findHolders: async (org: string, asked: string[]) => {
        calls.push(`holders ${org} ${asked.join()}`);
        return holders.filter((h) => asked.includes(h.address)).map((h) => ({ ...h }));
      },
      listFieldsByIds: async (ids: string[]) => ids.filter((id) => !id.startsWith('gone')).map((_id) => ({ _id, orgId: ORG })),
      settleHolds: async (org: string, ids: string[]) => {
        calls.push(`settle ${org} ${ids.join()}`);
        settle();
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

  const ask = async (body: unknown, claims: Record<string, unknown> = { orgId: ORG, scopes: ['push_address:read'] }) => {
    const res = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/api/v1/users/internal/push-addresses`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: `Bearer ${jwt.sign(claims, SECRET, { expiresIn: '1m' })}` },
      body: JSON.stringify(body),
    });
    return { status: res.status, body: (await res.json()) as { answers?: Array<Record<string, unknown>> } };
  };

  it('an address of a removed account counts as used before anybody noted it, for its own organisation only', async () => {
    const answer = async (orgId: string) =>
      (await ask({ addresses: ['Removed@example.com'] }, { orgId, scopes: ['push_address:read'] })).body.answers![0]!.usedBefore;
    expect([await answer(ORG), await answer('b'.repeat(24))]).to.deep.equal([true, false]);
  });

  it('answers each address as it was asked, accounts read before used addresses, in the org of the token', async () => {
    holders = [
      holder('dana@example.com', { hold: 'full', life: 'l1' }),
      holder('moved@example.com', { hold: 'directory-moved:scim:7' }),
      holder('same@example.com', { hold: 'directory:scim:8' }),
    ];
    used = ['dana@example.com', 'gone@example.com'];
    const res = await ask({ addresses: ['DANA@example.com', 'moved@example.com', 'same@example.com', 'gone@example.com', 'new@example.com'] });
    expect(res.status).to.equal(200);
    const none = { accountId: null, life: null, onHold: false };
    expect(res.body).to.deep.equal({
      answers: [
        { address: 'DANA@example.com', accountId: 'id-dana@example.com', life: 'l1', onHold: true, usedBefore: true },
        { address: 'moved@example.com', accountId: 'id-moved@example.com', life: null, onHold: true, usedBefore: false },
        { address: 'same@example.com', accountId: 'id-same@example.com', life: null, onHold: false, usedBefore: false },
        { address: 'gone@example.com', ...none, usedBefore: true },
        { address: 'new@example.com', ...none, usedBefore: false },
      ],
    });
    expect(calls.map((c) => c.split(' ').slice(0, 2).join(' '))).to.deep.equal([`holders ${ORG}`, `used ${ORG}`, `mine ${ORG}`]);
    // Remembered before the answer, for the accounts that have one of the addresses.
    expect(calls[2]).to.equal(`mine ${ORG} dana@example.com=id-dana@example.com,moved@example.com=id-moved@example.com,same@example.com=id-same@example.com`);
  });

  it('an account with a change nobody has looked at is on hold, whatever it says itself', async () => {
    holders = [holder('dana@example.com'), holder('free@example.com')];
    changes = [{ id: '1', userId: 'id-dana@example.com', back: true, at: new Date() }];
    const { body } = await ask({ addresses: ['dana@example.com', 'free@example.com'] });
    expect(body.answers?.map((a) => a.onHold)).to.deep.equal([true, false]);
  });

  it('an earlier change is history to the first custom source, and one it found beside another source is not', async () => {
    holders = [holder('dana@example.com')];
    had = false;
    changes = [{ id: '1', userId: 'id-dana@example.com', back: true, at: new Date() }];
    expect((await ask({ addresses: ['dana@example.com'] })).body.answers?.[0]?.onHold).to.equal(false);
    expect(calls.slice(0, 2)).to.deep.equal([`settled ${ORG} 1`, `note ${ORG}`]);
    changes = [{ id: '2', userId: 'id-dana@example.com', back: true, at: new Date() }];
    expect((await ask({ addresses: ['dana@example.com'] })).body.answers?.[0]?.onHold).to.equal(true);
  });

  it('where it is not known whether there was a source, as after a restore, no earlier change is history', async () => {
    holders = [holder('dana@example.com')];
    had = null;
    changes = [{ id: '1', userId: 'id-dana@example.com', back: true, at: new Date() }];
    expect((await ask({ addresses: ['dana@example.com'] })).body.answers?.[0]?.onHold).to.equal(true);
    expect([had, changes.map((c) => c.id)]).to.deep.equal([true, ['1']]);
  });

  it('after a start, an organisation with a change waits for its own look, and only then', async () => {
    startFirstPass();
    changes = [{ id: '1', userId: 'x', back: true, at: new Date() }];
    const early = await ask({ addresses: ['a@example.com'] });
    expect([early.status, calls]).to.deep.equal([503, []]);
    expect(early.body).to.not.have.property('answers');
    expect(takeAsked(), 'the pass looks at it next').to.deep.equal([ORG]);
    noteLooked('f'.repeat(24));
    expect((await ask({ addresses: ['a@example.com'] })).status, 'another organisation was looked at').to.equal(503);
    noteLooked(ORG);
    expect((await ask({ addresses: ['a@example.com'] })).status).to.equal(200);
  });

  it('after a start, an organisation without a change is answered at once', async () => {
    startFirstPass();
    expect((await ask({ addresses: ['a@example.com'] })).status).to.equal(200);
    expect(takeAsked()).to.deep.equal([]);
  });

  it('looks up an account left unchecked, but not one that was never switched on', async () => {
    holders = [holder('left@example.com', { hold: 'unchecked' }), holder('off@example.com', { hold: 'unchecked', switchedOff: true })];
    settle = () => {
      holders[0]!.hold = null;
    };
    const res = await ask({ addresses: ['left@example.com', 'off@example.com'] });
    expect(res.body.answers?.map((a) => a.onHold)).to.deep.equal([false, true]);
    expect(calls.filter((c) => c.startsWith('settle'))).to.deep.equal([`settle ${ORG} id-left@example.com`]);
  });

  it('gives no answer when an unchecked account cannot be looked up', async () => {
    holders = [holder('left@example.com', { hold: 'unchecked' })];
    settle = () => {
      throw new Error('no database');
    };
    const res = await ask({ addresses: ['left@example.com', 'other@example.com'] });
    expect(res.status).to.be.at.least(500);
    expect(res.body).to.not.have.property('answers');
  });

  it('notes the source before it answers, once, and gives no answer when it cannot', async () => {
    for (const before of [null, false]) {
      [had, calls] = [before, []];
      expect((await ask({ addresses: ['a@example.com'] })).status).to.equal(200);
      expect((await ask({ addresses: ['a@example.com'] })).status).to.equal(200);
      expect(calls[0]).to.equal(`note ${ORG}`);
      expect(calls.filter((c) => c.startsWith('note'))).to.have.length(1);
    }
    [had, noteFails, calls] = [false, true, []];
    const res = await ask({ addresses: ['a@example.com'] });
    expect(res.status).to.be.at.least(500);
    expect(calls).to.deep.equal([`note ${ORG}`]);
  });

  it('refuses any other body', async () => {
    const many = Array.from({ length: ADDRESS_BATCH + 1 }, (_, i) => `u${i}@example.com`);
    for (const body of [{}, { addresses: [] }, { addresses: many }, { addresses: [7] }, { addresses: ['a@b.c'], orgId: 'x' }, { addresses: ['a\u0000b@c.d'] }, { addresses: ['x'.repeat(321)] }])
      expect((await ask(body)).status, JSON.stringify(body).slice(0, 60)).to.equal(400);
    expect(calls).to.deep.equal([]);
    expect((await ask({ addresses: many.slice(1) })).status).to.equal(200);
  });

  it('answers only its own scope, and only with an org', async () => {
    const body = { addresses: ['a@example.com'] };
    for (const claims of [{ orgId: ORG, scopes: ['user:lookup'] }, { orgId: ORG, scopes: ['push_door:close'] }, { scopes: ['push_address:read'] }])
      expect((await ask(body, claims)).status, JSON.stringify(claims)).to.be.within(400, 403);
    expect(calls).to.deep.equal([]);
  });
});
