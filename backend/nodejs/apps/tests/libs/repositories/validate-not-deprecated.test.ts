import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { putFeedback } from '../../../src/libs/repositories/conversation/row-writer/mongo';
import { MongoNotificationRepository } from '../../../src/libs/repositories/notification/mongo';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';

const id = () => String(new mongoose.Types.ObjectId());

// Mongoose 10 removes `Document.prototype.validateSync()`, and 9.x warns on every call.
describe('the document repositories validate without the deprecated validateSync()', () => {
  let emitWarning: sinon.SinonSpy;
  let findOneAndUpdate: sinon.SinonStub;

  beforeEach(() => {
    emitWarning = sinon.spy(process, 'emitWarning');
    findOneAndUpdate = sinon.stub(ChatSessionMessage, 'findOneAndUpdate').resolves(null);
  });

  afterEach(() => {
    const warnings = emitWarning.args.map(([warning]) => String(warning));
    sinon.restore();
    expect(warnings.filter((warning) => warning.includes('validateSync'))).to.deep.equal([]);
  });

  it('putFeedback rejects with the schema ValidationError and writes nothing', async () => {
    const error = await putFeedback(id(), id(), { ratings: { accuracy: 9 } }).then(
      () => undefined,
      (e: unknown) => e,
    );
    expect(error).to.be.instanceOf(mongoose.Error.ValidationError);
    expect((error as mongoose.Error.ValidationError).message).to.equal(
      'ChatSessionMessage validation failed: feedback.0.ratings.accuracy: Path `ratings.accuracy` (9) is more than maximum allowed value (5).',
    );
    expect(Object.keys((error as mongoose.Error.ValidationError).errors)).to.deep.equal(['feedback.0.ratings.accuracy']);
    expect(findOneAndUpdate.called).to.equal(false);
  });

  it('putFeedback checks the feedback alone, and writes the cast entry', async () => {
    const provider = id();
    // the row has none of the fields a message requires: only `feedback` is validated
    expect(await putFeedback(id(), id(), { isHelpful: true, feedbackProvider: provider })).to.equal(null);
    const entry = findOneAndUpdate.firstCall.args[1][0].$set.feedback.$concatArrays[1].$literal[0];
    expect(entry.isHelpful).to.equal(true);
    expect(entry.feedbackProvider).to.be.instanceOf(mongoose.Types.ObjectId);
    expect(String(entry.feedbackProvider)).to.equal(provider);
  });

  it('invalidPaths names the fields the schema refuses, and nothing for a valid row', async () => {
    const repo = new MongoNotificationRepository();
    const valid = { orgId: id(), assignedTo: id(), type: 'x', severity: 'info', originService: 'AI Service' };
    expect(await repo.invalidPaths(valid)).to.deep.equal([]);
    const invalid = { ...valid, assignedTo: 'not-an-id', type: '', severity: 'loud', status: 'gone', originService: 'Elsewhere', visibleAt: 'never' };
    expect((await repo.invalidPaths(invalid as never)).sort()).to.deep.equal([
      'assignedTo',
      'originService',
      'severity',
      'status',
      'type',
      'visibleAt',
    ]);
  });
});
