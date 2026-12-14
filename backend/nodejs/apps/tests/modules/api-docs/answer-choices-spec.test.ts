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
  kind: 'answer_choices',
  id: 'block-1',
  label: 'Choose one to go on',
  options: [{ id: 'o1', recordId: 'rec-1' }, { id: 'o2' }],
};

describe('the spec for answer choices matches the server', () => {
  const offerBody =
    spec.paths['/agent-harness/internal/runs/{runId}/followups'].post.requestBody
      .content['application/json'].schema;

  // OpenAPI 3.0 cannot count items by kind (no `contains`), so four questions or two blocks are refused by the route
  // alone; the spec says so in its description.
  for (const [what, items] of [
    ['three questions and a block', [question(1), question(2), question(3), block]],
    ['a block alone', [block]],
    ['three questions', [question(1), question(2), question(3)]],
    ['five items', [question(1), question(2), question(3), block, block]],
    ['no items', []],
    ['a block with an extra field', [{ ...block, title: 'A title' }]],
  ] as const) {
    it(`the worker's follow-ups request: ${what} is taken by the spec exactly when the route takes it`, () => {
      const body = { attemptId: 'attempt-1', fence: 1, items };
      const served = offerFollowupsSchema.safeParse({
        params: { runId: 'run-1' },
        body,
      }).success;
      expect(valid(offerBody, body)).to.equal(served);
    });
  }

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
