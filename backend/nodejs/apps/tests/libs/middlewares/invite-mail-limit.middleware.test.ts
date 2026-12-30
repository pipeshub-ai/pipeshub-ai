import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  createInviteMailLimiter,
  INVITE_MAILS_PER_ADDRESS_PER_HOUR,
  type InviteMail,
} from '../../../src/libs/middlewares/invite-mail-limit.middleware';
import { UserController } from '../../../src/modules/user_management/controller/users.controller';
import { setUserRepository } from '../../../src/libs/repositories/user';
import { ForbiddenError, TooManyRequestsError } from '../../../src/libs/errors/http.errors';

describe('createInviteMailLimiter', () => {
  const logger = { warn: sinon.stub(), error: sinon.stub() };
  let counters: Map<string, number>;
  let redis: { increment: sinon.SinonStub };
  const before = process.env.INVITE_MAILS_PER_HOUR;

  /** Sends one invitation request; the refusal, or undefined when it goes ahead. */
  const send = async (mail: InviteMail, userId = 'u1') => {
    const next = sinon.stub();
    const res = { setHeader: sinon.stub() };
    await createInviteMailLimiter(redis, logger as never, () => mail)({ user: { userId, orgId: 'o1' } } as never, res as never, next);
    expect(next.calledOnce).to.equal(true);
    const refusal = next.firstCall.args[0];
    if (refusal) expect(res.setHeader.firstCall.args[0]).to.equal('Retry-After');
    return refusal;
  };

  beforeEach(() => {
    process.env.INVITE_MAILS_PER_HOUR = '100';
    counters = new Map();
    redis = {
      increment: sinon.stub().callsFake(async (key: string, { by = 1 }: { by?: number }) => {
        counters.set(key, (counters.get(key) ?? 0) + by);
        return counters.get(key);
      }),
    };
  });
  afterEach(() => {
    if (before === undefined) delete process.env.INVITE_MAILS_PER_HOUR;
    else process.env.INVITE_MAILS_PER_HOUR = before;
    sinon.resetHistory();
  });

  it('counts the recipients of one person, not the requests, and leaves the others alone', async () => {
    const batch = { count: 60, to: Array.from({ length: 60 }, (_, i) => `p${i}@example.com`) };
    expect(await send(batch)).to.equal(undefined);
    expect(await send(batch)).to.be.instanceOf(TooManyRequestsError);
    expect(await send(batch, 'u2')).to.equal(undefined);
  });

  it('stops repeated invitations to one address, whoever sends them and however it is written', async () => {
    for (let i = 0; i < INVITE_MAILS_PER_ADDRESS_PER_HOUR; i++)
      expect(await send({ count: 1, to: ['Ada@Example.com'] }, `u${i}`)).to.equal(undefined);
    expect(await send({ count: 1, to: [' ada@example.com'] }, 'someone')).to.be.instanceOf(TooManyRequestsError);
    expect(await send({ count: 1, to: ['bob@example.com'] }, 'someone')).to.equal(undefined);
  });

  it('a refused request gives back what it counted', async () => {
    for (let i = 0; i < INVITE_MAILS_PER_ADDRESS_PER_HOUR; i++) await send({ count: 1, to: ['ada@example.com'] });
    for (let i = 0; i < INVITE_MAILS_PER_ADDRESS_PER_HOUR; i++)
      expect(await send({ count: 2, to: ['ada@example.com', 'bob@example.com'] })).to.be.instanceOf(TooManyRequestsError);
    expect(await send({ count: 1, to: ['bob@example.com'] })).to.equal(undefined);
    expect(await send({ count: 200, to: [] })).to.be.instanceOf(TooManyRequestsError);
    expect(await send({ count: 80, to: [] })).to.equal(undefined);
  });

  it('says that nobody was invited and which limit it was, and never names the address', async () => {
    for (let i = 0; i < INVITE_MAILS_PER_ADDRESS_PER_HOUR; i++) await send({ count: 1, to: ['ada@example.com'] }, `u${i}`);
    const list = await send({ count: 2, to: ['bob@example.com', 'ada@example.com'] }, 'someone');
    expect(list.message).to.match(/^Nobody was invited: an address in this list/).and.not.include('ada');
    expect((await send({ count: 1, to: ['ada@example.com'] }, 'someone')).message).to.match(/^The invitation was not sent: this address/);
    expect((await send({ count: 101, to: [] }, 'someone')).message).to.match(/^Nobody was invited: one person can send 100 invitations/);
  });

  it('finds an address that is hidden among many others', async () => {
    process.env.INVITE_MAILS_PER_HOUR = '100000';
    const padded = (round: number) => ['ada@example.com', ...Array.from({ length: 30 }, (_, i) => `r${round}p${i}@example.com`)];
    for (let i = 0; i < INVITE_MAILS_PER_ADDRESS_PER_HOUR; i++)
      expect(await send({ count: 31, to: padded(i) })).to.equal(undefined);
    expect(await send({ count: 31, to: padded(99) })).to.be.instanceOf(TooManyRequestsError);
  });

  it('counts an invitation sent again by its address, in the bucket of the first one', async () => {
    const controller = Object.create(UserController.prototype) as UserController;
    const found = sinon.stub(controller as never as { userToInviteAgain(): unknown }, 'userToInviteAgain');
    found.resolves({ email: 'ada@example.com' });
    const again = await controller.inviteMailOfUser({ params: { id: 'u9' } } as never);
    expect(again).to.deep.equal({ count: 1, to: ['ada@example.com'] });
    for (let i = 0; i < INVITE_MAILS_PER_ADDRESS_PER_HOUR; i++) await send({ count: 1, to: ['ada@example.com'] });
    expect(await send(again)).to.be.instanceOf(TooManyRequestsError);
    found.resolves(null);
    expect(await controller.inviteMailOfUser({ params: { id: 'gone' } } as never)).to.deep.equal({ count: 0, to: [] });
  });

  describe('what a list mails', () => {
    const group = '6650f0f0f0f0f0f0f0f0f0f0';
    const user = { userId: 'u1', orgId: 'o1' };
    let controller: UserController;
    let allowed: sinon.SinonStub;

    beforeEach(() => {
      controller = Object.create(UserController.prototype) as UserController;
      allowed = sinon.stub(controller as never as { assertMemberInviteConstraints(): unknown }, 'assertMemberInviteConstraints').resolves();
      setUserRepository({
        listByEmails: async () => [
          { email: 'old@example.com', hasLoggedIn: true, isDeleted: false },
          { email: 'pending@example.com', hasLoggedIn: false, isDeleted: false },
          { email: 'gone@example.com', hasLoggedIn: true, isDeleted: true },
        ],
      } as never);
    });
    afterEach(() => { setUserRepository(); });

    const ofFile = (text?: string, groupIds?: string) =>
      controller.inviteMailOfFile({ user, body: { groupIds, ...(text ? { fileBuffer: { buffer: Buffer.from(text) } } : {}) } } as never);
    const ofList = (emails: string[], body = {}) => controller.inviteMailOfList({ user, body: { emails, ...body } } as never);

    it('counts the addresses of an uploaded list', async () => {
      expect(await ofFile('email\nAda@example.com\nbob@example.com\nada@example.com\ninvalid@\n'))
        .to.deep.equal({ count: 2, to: ['ada@example.com', 'bob@example.com'] });
      expect(await ofFile()).to.deep.equal({ count: 0, to: [] });
      expect(await ofFile('email\nada@example.com\n', 'not json')).to.deep.equal({ count: 0, to: [] });
    });

    it('leaves out who signed in already, and counts pending and removed people', async () => {
      const mailed = ['new@example.com', 'pending@example.com', 'gone@example.com'];
      expect(await ofList(['NEW@example.com', 'old@example.com', 'pending@example.com', 'gone@example.com', 'new@example.com']))
        .to.deep.equal({ count: 3, to: mailed });
      expect(await ofFile('email\nold@example.com\nnew@example.com\n')).to.deep.equal({ count: 1, to: ['new@example.com'] });
    });

    it('counts nothing for a list the handler refuses', async () => {
      expect(await ofList(['new@example.com', 'invalid@'])).to.deep.equal({ count: 0, to: [] });
      allowed.rejects(new ForbiddenError('Members cannot assign groups when inviting'));
      expect(await ofList(['new@example.com'], { groupIds: [group] })).to.deep.equal({ count: 0, to: [] });
      expect(await ofFile('email\nnew@example.com\n', JSON.stringify([group]))).to.deep.equal({ count: 0, to: [] });
    });
  });

  it('tells a refused sender to wait for the end of the hour it was counted in', async () => {
    const clock = sinon.useFakeTimers({ now: 3_600_000 * 10 - 1_000, toFake: ['Date'] });
    try {
      redis.increment.callsFake(async () => {
        clock.setSystemTime(3_600_000 * 10 + 5_000);
        return 1_000;
      });
      const res = { setHeader: sinon.stub() };
      const mail = () => ({ count: 1, to: [] });
      await createInviteMailLimiter(redis, logger as never, mail)({ user: { userId: 'u1', orgId: 'o1' } } as never, res as never, () => undefined);
      expect(res.setHeader.firstCall.args).to.deep.equal(['Retry-After', '0']);
    } finally {
      clock.restore();
    }
  });

  it('keeps no address in a key, and lets the invitation go ahead when Redis is down', async () => {
    await send({ count: 1, to: ['ada@example.com'] });
    expect([...counters.keys()].join()).to.not.include('ada');
    redis.increment.rejects(new Error('redis down'));
    expect(await send({ count: 1, to: ['ada@example.com'] })).to.equal(undefined);
    expect(logger.error.calledOnce).to.equal(true);
  });
});
