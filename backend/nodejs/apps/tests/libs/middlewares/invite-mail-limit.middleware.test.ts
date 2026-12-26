import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  createInviteMailLimiter,
  INVITE_MAILS_PER_ADDRESS_PER_HOUR,
  type InviteMail,
} from '../../../src/libs/middlewares/invite-mail-limit.middleware';
import { UserController } from '../../../src/modules/user_management/controller/users.controller';
import { TooManyRequestsError } from '../../../src/libs/errors/http.errors';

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

  it('counts the addresses of an uploaded list', () => {
    const controller = Object.create(UserController.prototype) as UserController;
    const mailOf = (buffer?: Buffer) => controller.inviteMailOfFile({ body: buffer ? { fileBuffer: { buffer } } : {} } as never);
    expect(mailOf(Buffer.from('email\nAda@example.com\nbob@example.com\nada@example.com\ninvalid@\n')))
      .to.deep.equal({ count: 2, to: ['ada@example.com', 'bob@example.com'] });
    expect(mailOf()).to.deep.equal({ count: 0, to: [] });
  });

  it('keeps no address in a key, and lets the invitation go ahead when Redis is down', async () => {
    await send({ count: 1, to: ['ada@example.com'] });
    expect([...counters.keys()].join()).to.not.include('ada');
    redis.increment.rejects(new Error('redis down'));
    expect(await send({ count: 1, to: ['ada@example.com'] })).to.equal(undefined);
    expect(logger.error.calledOnce).to.equal(true);
  });
});
