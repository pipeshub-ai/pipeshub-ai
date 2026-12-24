/** The messages added to an answer that is generated again, as they are queued on its new run. */
import { expect } from 'chai';
import { queuedAgain } from '../../../src/modules/agent-harness/domain/steering';
import { inlineContent } from '../../../src/modules/agent-harness/projection/timeline';

const run = { actorId: 'user-a', requires: { schemaVersion: 1, foldVersion: 5, features: ['run_gates'] } } as never;

describe('Messages added to an answer that is generated again', () => {
  it('wait on the new run in their order, numbered from one, as sent by the person it runs for', () => {
    const file = { recordId: 'rec-1', recordName: 'policy.pdf', other: 'left out' };
    const again = queuedAgain(run, [
      { query: 'And for contractors?', attachments: [] },
      { query: 'And in this file?', attachments: [file] },
    ]);
    expect([again.fields.inputSeq, again.fields.pendingInputs]).to.deep.equal([2, [1, 2]]);
    expect(
      again.events.map((e) => [e.type, e.data?.['messageSeq'], inlineContent(e.data?.['textRef']), e.data?.['attachments']]),
    ).to.deep.equal([
      ['input.queued', 1, 'And for contractors?', undefined],
      ['input.queued', 2, 'And in this file?', [{ recordId: 'rec-1', recordName: 'policy.pdf' }]],
    ]);
    expect(JSON.stringify(again.events.map((e) => e.data?.['by']))).to.contain('user-a');
  });

  it('only a worker that reads them may take the run; what it needed before stays', () => {
    const plain = queuedAgain(run, [{ query: 'q', attachments: [] }]);
    expect(plain.fields.requires).to.deep.include({ schemaVersion: 1, foldVersion: 5 });
    expect(plain.fields.requires?.features).to.have.members(['run_gates', 'steering', 'steering_by']);
    const withFile = queuedAgain(run, [
      { query: 'q', attachments: [] },
      { query: 'q', attachments: [{ recordId: 'rec-1' }] },
    ]);
    expect(withFile.features).to.have.members(['steering', 'steering_by', 'steering_references']);
    expect(withFile.fields.requires?.features).to.include('steering_references');
  });

  it('none: the run is as it was', () => {
    expect(queuedAgain(run, [])).to.deep.equal({ fields: {}, events: [], features: [] });
  });
});
