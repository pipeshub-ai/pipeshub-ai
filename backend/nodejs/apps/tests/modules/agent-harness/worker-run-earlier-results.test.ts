import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import { runFromDocument } from '../../../src/libs/repositories/agent-harness/execution/document';
import { workerRun } from '../../../src/modules/agent-harness/domain/steering';
import { goldenSpecSubject } from './support/golden-run-spec';

/**
 * The names the worker's run model accepts (`HarnessRun` in the worker's contracts): each field's alias, or its own
 * name when it has none. The model forbids any other field, so a claim of a run carrying one is refused.
 */
function workerRunFields(): Set<string> {
  const source = readFileSync(
    join(__dirname, '../../../../../python/app/harness/contracts/state.py'),
    'utf8',
  );
  const start = source.indexOf('\nclass HarnessRun(WireModel):');
  expect(start, 'the worker run model').to.be.greaterThan(-1);
  const next = source.indexOf('\nclass ', start + 1);
  const body = source.slice(start, next === -1 ? undefined : next);
  const fields = new Set<string>();
  for (const line of body.split('\n')) {
    const field = /^ {4}([a-z_][a-z0-9_]*)\s*:/.exec(line);
    if (field === null) continue;
    const alias = /alias="([^"]+)"/.exec(line);
    fields.add(alias !== null ? alias[1]! : field[1]!);
  }
  return fields;
}

describe('earlierResults: a marked run as the worker reads it', () => {
  // As stored: admission marks a follow-up in a chat nobody else reads, after a turn that used tools.
  const stored = { ...goldenSpecSubject().run, earlierResults: true };

  it('the stored run keeps the mark, so the conversation writer marks the answer', () => {
    expect(runFromDocument(stored).earlierResults).to.equal(true);
  });

  it('the worker is sent no field its strict run model would refuse, the mark included', () => {
    const known = workerRunFields();
    expect([...known]).to.include.members(['runId', 'orgId', 'input']);
    const sent = workerRun(runFromDocument(stored)) as unknown as Record<
      string,
      unknown
    >;
    expect(sent).to.not.have.property('earlierResults');
    expect(Object.keys(sent).filter((key) => !known.has(key))).to.deep.equal(
      [],
    );
  });
});
