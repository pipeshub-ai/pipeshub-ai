import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import yaml from 'js-yaml';
import Ajv from 'ajv';
import { offerFollowupsSchema } from '../../../src/modules/agent-harness/transport/followups-controller';
import { parseAnswerChoices } from '../../../src/libs/utils/answer-choices';

/**
 * The spec's schemas for answer choices say what the server takes and returns: the worker's follow-ups request is
 * checked against the route's own validator, and a message's block against the parser that every stored block and
 * every response goes through.
 */
const spec = yaml.load(
  readFileSync(
    join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml'),
    'utf8',
  ),
) as any;

/** The schema with every `#/components/schemas/...` reference replaced by its target (these have no cycles). */
const resolved = (schema: unknown): unknown => {
  if (Array.isArray(schema)) return schema.map(resolved);
  if (typeof schema !== 'object' || schema === null) return schema;
  const ref = (schema as { $ref?: string }).$ref;
  if (typeof ref === 'string')
    return resolved(spec.components.schemas[ref.replace('#/components/schemas/', '')]);
  return Object.fromEntries(
    Object.entries(schema).map(([key, value]) => [key, resolved(value)]),
  );
};
const ajv = new Ajv({ allErrors: true });
const valid = (schema: unknown, value: unknown): boolean =>
  ajv.validate(resolved(schema) as object, value) as boolean;

const question = (n: number) => ({ text: `Next question ${String(n)}?` });
const block = {
  id: 'block-1',
  label: 'Choose one to go on',
  options: [{ id: 'o1', recordId: 'rec-1' }, { id: 'o2' }],
};

describe('the spec for answer choices matches the server', () => {
  const offerBody =
    spec.paths['/agent-harness/internal/runs/{runId}/followups'].post.requestBody
      .content['application/json'].schema;

  // OpenAPI 3.0 cannot say "items may be empty only beside a block", so no questions and no block is refused by the
  // route alone; the spec says so in its description.
  const three = [question(1), question(2), question(3)];
  for (const [what, offer, specTakes] of [
    ['three questions and a block', { items: three, answerChoices: block }, true],
    ['a block alone', { items: [], answerChoices: block }, true],
    ['three questions', { items: three }, true],
    ['four questions', { items: [...three, question(4)] }, false],
    ['a block among the questions', { items: [question(1), block] }, false],
    ['two blocks', { items: [], answerChoices: [block, block] }, false],
    ['a block with a kind', { items: [], answerChoices: { kind: 'answer_choices', ...block } }, false],
    ['nothing at all', { items: [] }, true],
    ['a block with an extra field', { items: [], answerChoices: { ...block, title: 'A title' } }, false],
  ] as const) {
    it(`the worker's follow-ups request: ${what} is ${specTakes ? 'taken' : 'refused'} by the spec and the route`, () => {
      const body = { attemptId: 'attempt-1', fence: 1, ...offer };
      const served = offerFollowupsSchema.safeParse({
        params: { runId: 'run-1' },
        body,
      }).success;
      expect(valid(offerBody, body)).to.equal(specTakes);
      // The one the spec cannot say: no questions and no block.
      expect(served).to.equal(specTakes && what !== 'nothing at all');
    });
  }

  it('keeps `followups` on every follow-ups response exactly as before, the block beside it', () => {
    const read = spec.components.schemas.AgentHarnessFollowups;
    expect(read.properties.followups).to.deep.equal({
      type: 'array',
      maxItems: 3,
      items: { $ref: '#/components/schemas/AgentHarnessFollowup' },
    });
    expect(read.required).to.deep.equal(['followups']);
    expect(valid(read, { followups: three, answerChoices: block })).to.equal(true);
    expect(valid(read, { followups: [question(1), block] })).to.equal(false);
  });

  it("a run's block has the same shape as a message's block", () => {
    const run = resolved(spec.components.schemas.AgentHarnessAnswerChoices) as Record<string, unknown>;
    const message = resolved(spec.components.schemas.Message.properties.answerChoices) as Record<string, unknown>;
    expect(Object.keys(run['properties'] as object)).to.deep.equal(Object.keys(message['properties'] as object));
    expect(run['required']).to.deep.equal(message['required']);
    expect(valid(run, parseAnswerChoices(block))).to.equal(true);
  });

  it("a message's block is what the parser keeps, and nothing else", () => {
    const answerChoices = spec.components.schemas.Message.properties.answerChoices;
    const kept = parseAnswerChoices({ ...block, title: 'A title' });
    expect(kept).to.not.have.property('title');
    expect(valid(answerChoices, kept)).to.equal(true);
    expect(valid(answerChoices, { ...kept, title: 'A title' })).to.equal(false);
    expect(
      valid(answerChoices, {
        ...kept,
        options: [{ id: 'o1', recordId: 'rec-1', title: 'A title' }],
      }),
    ).to.equal(false);
  });
});
