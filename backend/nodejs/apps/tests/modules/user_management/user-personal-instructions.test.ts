/**
 * PATCH /users/:id/personal-instructions: a person saves how they want the assistant to answer them, on their own
 * account only, and the user event carries the text to the graph user the chat prompt reads.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as userRepository from '../../../src/libs/repositories/user';
import { UserController } from '../../../src/modules/user_management/controller/users.controller';
import { ForbiddenError, NotFoundError } from '../../../src/libs/errors/http.errors';
import { EventType } from '../../../src/modules/user_management/services/entity_events.service';
import { withoutOthersInstructions } from '../../../src/modules/user_management/utils/hide-email';

const ME = '507f1f77bcf86cd799439011';
const SOMEONE_ELSE = '507f1f77bcf86cd799439012';

describe('Saving personal instructions on the account', () => {
  let updateProfile: sinon.SinonStub;
  let eventService: { start: sinon.SinonStub; stop: sinon.SinonStub; publishEvent: sinon.SinonStub };
  let controller: UserController;

  beforeEach(() => {
    updateProfile = sinon.stub();
    sinon.stub(userRepository, 'getUserRepository').returns({ updateProfile } as never);
    eventService = { start: sinon.stub().resolves(), stop: sinon.stub().resolves(), publishEvent: sinon.stub().resolves() };
    controller = Object.create(UserController.prototype) as UserController;
    (controller as unknown as { eventService: unknown }).eventService = eventService;
  });
  afterEach(() => sinon.restore());

  const call = async (id: string, personalInstructions: string) => {
    const res = { json: sinon.spy() };
    const next = sinon.spy();
    await controller.updatePersonalInstructions(
      { user: { userId: ME, orgId: 'org1' }, params: { id }, body: { personalInstructions } } as never,
      res as never,
      next,
    );
    return { res, next };
  };

  const saved = (personalInstructions: string) => ({
    _id: ME, orgId: 'org1', fullName: 'Asha Rao', designation: 'Analyst', email: 'a@example.com', personalInstructions,
  });

  it("writes the text on the caller's own account, answers it, and sends it to the graph user", async () => {
    updateProfile.resolves(saved('Answer briefly.'));
    const { res, next } = await call(ME, 'Answer briefly.');
    expect(next.called).to.equal(false);
    expect(updateProfile.calledOnceWithExactly('org1', ME, { personalInstructions: 'Answer briefly.' })).to.equal(true);
    expect(res.json.calledOnceWithExactly({ personalInstructions: 'Answer briefly.' })).to.equal(true);
    const event = eventService.publishEvent.firstCall.args[0];
    expect(event.eventType).to.equal(EventType.UpdateUserEvent);
    // The rest of the profile rides along: the consumer writes the names and job title from every update.
    expect(event.payload).to.include({
      userId: ME, orgId: 'org1', personalInstructions: 'Answer briefly.', designation: 'Analyst', email: 'a@example.com',
    });
  });

  it('sends an empty text when they are removed, so the graph user loses them too', async () => {
    updateProfile.resolves(saved(''));
    const { res } = await call(ME, '');
    expect(eventService.publishEvent.firstCall.args[0].payload.personalInstructions).to.equal('');
    expect(res.json.calledOnceWithExactly({ personalInstructions: '' })).to.equal(true);
  });

  it('takes the caller\'s own id in capitals too: the same account', async () => {
    updateProfile.resolves(saved('Answer briefly.'));
    const { next } = await call(ME.toUpperCase(), 'Answer briefly.');
    expect(next.called).to.equal(false);
    expect(updateProfile.calledOnce).to.equal(true);
  });

  it("refuses another person's account, writing and sending nothing", async () => {
    const { res, next } = await call(SOMEONE_ELSE, 'Answer briefly.');
    expect(next.firstCall.args[0]).to.be.instanceOf(ForbiddenError);
    expect(updateProfile.called).to.equal(false);
    expect(eventService.publishEvent.called).to.equal(false);
    expect(res.json.called).to.equal(false);
  });

  it('answers 404 when the account was removed, sending nothing', async () => {
    updateProfile.resolves(null);
    const { next } = await call(ME, 'Answer briefly.');
    expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
    expect(eventService.publishEvent.called).to.equal(false);
  });
});

describe("Reads of someone else's record leave out their personal instructions", () => {
  const record = { _id: ME, fullName: 'Asha Rao', personalInstructions: 'Answer briefly.' };

  it('keeps them on the caller\'s own record, in either case of the id', () => {
    expect(withoutOthersInstructions(record, ME)).to.include({ personalInstructions: 'Answer briefly.' });
    expect(withoutOthersInstructions(record, ME.toUpperCase())).to.include({ personalInstructions: 'Answer briefly.' });
    // A graph user names the account in `userId`.
    expect(withoutOthersInstructions({ userId: ME, personalInstructions: 'x' }, ME)).to.include({ personalInstructions: 'x' });
  });

  it('drops them for anyone else, an admin included, and leaves the rest of the record', () => {
    expect(withoutOthersInstructions(record, SOMEONE_ELSE)).to.deep.equal({ _id: ME, fullName: 'Asha Rao' });
    expect(withoutOthersInstructions(record, undefined)).to.not.have.property('personalInstructions');
  });

  it('returns a record without them as it is', () => {
    const plain = { _id: ME, fullName: 'Asha Rao' };
    expect(withoutOthersInstructions(plain, SOMEONE_ELSE)).to.equal(plain);
  });
});
