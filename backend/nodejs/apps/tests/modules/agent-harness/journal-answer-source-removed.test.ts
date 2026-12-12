/**
 * A deleted record's redaction marks the run's `x.pipeshub.answer.finalized` with `sourceRemoved` (part or whole), as
 * it marks a stored answer: the contract takes it, and the completion and its final part carry it, so the web chat
 * words it in the reader's language.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { JournalEvent, validateJournalAppend } from '../../../src/modules/agent-harness/domain/journal';
import { foldTimeline } from '../../../src/modules/agent-harness/projection/timeline';
import { buildCompletion, buildParts, finalAnswer } from '../../../src/modules/agent-harness/projection/transcript';

const RUN = 'run-sr';

function journal(answer: Record<string, unknown>): JournalEvent[] {
  const specs: Array<[string, Record<string, unknown>, 'node' | 'worker']> = [
    ['run.admitted', { runKind: 'scheduled', principalRef: 'p_user' }, 'node'],
    ['run.claimed', { attempt: 1, fence: 1, leaseMs: 60000 }, 'node'],
    ['x.pipeshub.answer.finalized', answer, 'worker'],
    ['run.completed', { outcome: 'answered' }, 'node'],
  ];
  return specs.map(
    ([type, data, writer], index) =>
      ({
        orgId: 'org-1', sessionId: 'ses-1', streamId: 'ses-1', seq: index + 1, runId: RUN,
        attemptId: writer === 'worker' ? `${RUN}.a1` : undefined, fence: writer === 'worker' ? 1 : undefined,
        type, schemaVersion: 1, critical: !type.startsWith('x.'), ts: '2026-12-11T12:00:00.000Z', writer,
        visibility: 'owner', data,
      }) as JournalEvent,
  );
}

const answered = (extra: Record<string, unknown> = {}) => ({
  outcome: 'answered', answer: '[1].', partTexts: ['[1].'], citations: [], confidence: 'Low', ...extra,
});
const appended = (data: Record<string, unknown>) => () =>
  validateJournalAppend({
    orgId: 'org-1', sessionId: 'ses-1', streamId: 'ses-1', runId: RUN, writer: 'worker',
    events: [{ type: 'x.pipeshub.answer.finalized', schemaVersion: 1, critical: false, visibility: 'owner', data }],
  } as never);

describe("a redacted answer's sourceRemoved travels from the journal to the completion", () => {
  it('the contract takes part or whole, and refuses anything else', () => {
    expect(appended(answered({ sourceRemoved: { scope: 'part' } }))).to.not.throw();
    expect(appended(answered({ sourceRemoved: { scope: 'whole' } }))).to.not.throw();
    expect(appended(answered({ sourceRemoved: { scope: 'all' } }))).to.throw();
    expect(appended(answered({ sourceRemoved: { scope: 'part', extra: 1 } }))).to.throw();
  });

  it('the completion and its final part carry it; an answer no redaction changed carries none', () => {
    const timeline = foldTimeline(journal(answered({ sourceRemoved: { scope: 'whole' } })), RUN);
    expect(buildCompletion(timeline)?.['sourceRemoved']).to.deep.equal({ scope: 'whole' });
    expect(buildParts(timeline).find((part) => part['isFinal'] === true)?.['sourceRemoved']).to.deep.equal({ scope: 'whole' });
    const plain = foldTimeline(journal(answered()), RUN);
    expect(buildCompletion(plain)).to.not.have.property('sourceRemoved');
    expect(buildParts(plain).find((part) => part['isFinal'] === true)).to.not.have.property('sourceRemoved');
  });

  it('a stopped completion carries it too', () => {
    const timeline = foldTimeline(journal(answered({ outcome: 'stopped', sourceRemoved: { scope: 'part' } })), RUN);
    expect(buildCompletion(timeline)?.['sourceRemoved']).to.deep.equal({ scope: 'part' });
  });

  it("a whole answer gets back no marker of the engine's files; a part one keeps them", () => {
    const withEngine = (scope: 'part' | 'whole') => {
      const timeline = foldTimeline(journal(answered({ answer: '', partTexts: [''], sourceRemoved: { scope } })), RUN);
      Object.assign(timeline, {
        engine: { kind: 'opencode' },
        artifacts: [{ card: true, lifecycle: 'published', fileName: 'report.md', recordId: 'rec-a', mimeType: 'text/markdown', artifactType: 'document', version: 1 }],
      });
      return finalAnswer(timeline)?.answer ?? '';
    };
    expect(withEngine('whole')).to.equal('');
    expect(withEngine('part')).to.include('::artifact[report.md]');
  });
});
