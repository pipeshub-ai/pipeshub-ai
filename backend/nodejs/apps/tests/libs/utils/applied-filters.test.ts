/**
 * `appliedFilters.people` reaches only the message's sender, through the real redaction and the controllers'
 * own owner rule (`messageActor` over the stored senderId, an ObjectId or a string): the asker, the owner, a
 * collaborator, a shared viewer and a forker who did not ask. The other keys stay for everyone.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import {
  messageActor,
  redactMessagesFor,
  viewerOf,
} from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { withPeopleOfSenderOnly } from '../../../src/modules/enterprise_search/utils/fork-conversation';
import { appliedFiltersFor } from '../../../src/libs/utils/applied-filters';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';

const OWNER = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const COLLAB = 'cccccccccccccccccccccccc';
const STRANGER = '999999999999999999999999';
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const LABEL = 'Priya Shah';
const PID = 'person-priya-1';
const appConfig: any = { aiBackend: 'http://ai', scopedJwtSecret: 's', jwtSecret: 's' };

const filters = () => ({
  people: [{ roles: ['author'], ids: [PID], labels: [LABEL] }],
  records: [],
});
const msg = (senderId?: unknown) => ({
  messageType: 'user_query',
  content: 'q',
  appliedFilters: filters(),
  ...(senderId === undefined ? {} : { senderId }),
});

describe('appliedFilters: the people a turn was filtered to reach only its sender', () => {
  beforeEach(() =>
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 200, data: { accessible: [] } } as any),
  );
  afterEach(() => sinon.restore());

  const cases: Array<[string, unknown, string, boolean]> = [
    ['owner asked (no senderId), owner reads', undefined, OWNER, true],
    ['owner asked, collaborator reads', undefined, COLLAB, false],
    ['owner asked, shared viewer reads', undefined, STRANGER, false],
    ['collaborator asked (ObjectId senderId), collaborator reads', new Types.ObjectId(COLLAB), COLLAB, true],
    ['collaborator asked (ObjectId senderId), owner reads', new Types.ObjectId(COLLAB), OWNER, false],
    ['collaborator asked (string senderId), shared viewer reads', COLLAB, STRANGER, false],
    ['senderId null means the owner, owner reads', null, OWNER, true],
    ['senderId null means the owner, collaborator reads', null, COLLAB, false],
  ];
  for (const [name, sender, viewer, keeps] of cases) {
    it(name, async () => {
      const [out]: any[] = await redactMessagesFor(appConfig, viewerOf(viewer, ORG), [msg(sender)] as any, (m) =>
        messageActor(m, OWNER),
      );
      const text = JSON.stringify(out);
      if (keeps) {
        expect(out.appliedFilters.people).to.deep.equal(filters().people);
      } else {
        expect(out.appliedFilters).to.not.have.property('people');
        expect(text).to.not.contain(LABEL).and.not.contain(PID);
      }
      expect(out.appliedFilters.records).to.deep.equal([]);
    });
  }

  it('an unknown owner fails closed (people dropped)', async () => {
    const [out]: any[] = await redactMessagesFor(appConfig, viewerOf(OWNER, ORG), [msg()] as any, () => undefined);
    expect(out.appliedFilters).to.not.have.property('people');
  });

  it('legacy fork by a forker who did not ask drops people; by the asker keeps them', () => {
    const notAsker = withPeopleOfSenderOnly(msg(new Types.ObjectId(COLLAB)) as any, OWNER, OWNER) as any;
    expect(notAsker.appliedFilters).to.not.have.property('people');
    expect(JSON.stringify(notAsker)).to.not.contain(LABEL);
    const asker = withPeopleOfSenderOnly(msg() as any, OWNER, OWNER) as any;
    expect(asker.appliedFilters.people).to.deep.equal(filters().people);
  });

  it('appliedFiltersFor keeps the object untouched for the sender and never mutates it', () => {
    const f = filters();
    const kept = appliedFiltersFor(f, OWNER, OWNER);
    expect(kept).to.equal(f);
    const shown = appliedFiltersFor(f, OWNER, COLLAB) as any;
    expect(shown).to.not.have.property('people');
    expect(f.people).to.have.length(1);
  });
});
