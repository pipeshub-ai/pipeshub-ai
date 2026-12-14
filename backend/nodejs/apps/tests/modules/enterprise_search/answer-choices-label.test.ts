import { expect } from 'chai';
import * as fs from 'fs';
import * as path from 'path';
import {
  RECORD_CHOICES_LABEL,
  answerChoicesOf,
  parseAnswerChoices,
  withReadableAnswerChoices,
} from '../../../src/libs/utils/answer-choices';
import {
  followupsOf,
  readableFollowups,
  storedFollowups,
  type Followup,
} from '../../../src/modules/agent-harness/domain/followups';

/**
 * A block of answer choices whose options name a record is stored and shown under one fixed label, whatever label the
 * extension wrote: the label could quote a record's title, and nothing taken from a record is stored. A block that
 * names no record keeps its label. The Python side applies the same rule with the same text.
 */
const TITLE = 'Plan for the north site';
const records = {
  id: 'blk-1',
  label: `More like ${TITLE}`,
  options: [{ id: 'o1', recordId: 'rec-a' }, { id: 'o2' }],
};
const plain = {
  id: 'blk-2',
  label: 'Try a shorter answer',
  options: [{ id: 'o1' }, { id: 'o2' }],
};

describe('answer choices: the label of a block of records', () => {
  it('is stored as the fixed label, never the text the extension wrote', () => {
    const { answerChoices } = answerChoicesOf({ answerChoices: records });
    expect(answerChoices?.label).to.equal(RECORD_CHOICES_LABEL);
    expect(JSON.stringify(answerChoices)).to.not.contain(TITLE);
  });

  it('a block stored before the rule is shown under the fixed label', () => {
    const shown = withReadableAnswerChoices(
      { messageType: 'bot_response', answerChoices: records },
      () => true,
    );
    expect((shown.answerChoices as { label: string }).label).to.equal(
      RECORD_CHOICES_LABEL,
    );
    expect(JSON.stringify(shown)).to.not.contain(TITLE);
  });

  it('a block that names no record keeps its label', () => {
    expect(parseAnswerChoices(plain)?.label).to.equal('Try a shorter answer');
  });

  it('the Python side holds the same label text', () => {
    const py = fs.readFileSync(
      path.resolve(
        __dirname,
        '../../../../../python/app/agents/agent_loop/answer_choices.py',
      ),
      'utf8',
    );
    expect(py).to.contain(
      `RECORD_CHOICES_LABEL: Final = ${JSON.stringify(RECORD_CHOICES_LABEL)}`,
    );
  });

  it('a reader whose readable options of a block of records name no record still sees the fixed label', () => {
    const shown = withReadableAnswerChoices(
      { messageType: 'bot_response', answerChoices: records },
      () => false,
    );
    expect((shown.answerChoices as { label: string }).label).to.equal(
      RECORD_CHOICES_LABEL,
    );
  });
});

describe('answer choices of a durable run: the label of a block of records', () => {
  const item = { kind: 'answer_choices', ...records } as unknown as Followup;
  const labelOf = (items: Followup[]): string | undefined =>
    (items.find((i) => 'kind' in i) as { label?: string } | undefined)?.label;

  it('is stored as the fixed label, never the text the extension wrote', () => {
    const stored = storedFollowups([item]);
    expect(labelOf(stored)).to.equal(RECORD_CHOICES_LABEL);
    expect(JSON.stringify(stored)).to.not.contain(TITLE);
    expect(labelOf(followupsOf({ items: [item] }) ?? [])).to.equal(
      RECORD_CHOICES_LABEL,
    );
  });

  it('a run stored before the rule is read with the fixed label, also when the readable options name no record', () => {
    for (const readable of [() => true, () => false]) {
      const read = readableFollowups([item], { owner: true, readable });
      expect(labelOf(read)).to.equal(RECORD_CHOICES_LABEL);
      expect(JSON.stringify(read)).to.not.contain(TITLE);
    }
  });

  it('a block that names no record keeps its label', () => {
    const plainItem = {
      kind: 'answer_choices',
      ...plain,
    } as unknown as Followup;
    expect(labelOf(storedFollowups([plainItem]))).to.equal(
      'Try a shorter answer',
    );
  });
});

describe('answer choices: the label rule over seeded blocks (FUZZ_SEED, FUZZ_N)', () => {
  it('a kept block whose options name a record has the fixed label; any other keeps its own', () => {
    const seed = Number(process.env.FUZZ_SEED ?? 20261204);
    let state = seed >>> 0 || 1;
    const rng = (): number => {
      state ^= state << 13;
      state >>>= 0;
      state ^= state >> 17;
      state ^= state << 5;
      state >>>= 0;
      return state / 2 ** 32;
    };
    const pick = <T>(xs: readonly T[]): T => xs[Math.floor(rng() * xs.length)]!;
    const labels: unknown[] = [
      'Pick one',
      'Budget memo, final (v3)',
      '',
      'x'.repeat(200),
      'x'.repeat(201),
      'é'.repeat(120),
      ' ',
      7,
      null,
    ];
    const records: unknown[] = [
      'rec-1',
      '',
      null,
      5,
      'r'.repeat(128),
      'r'.repeat(129),
      'MISSING',
    ];
    let kept = 0;
    for (let i = 0; i < Number(process.env.FUZZ_N ?? 500); i++) {
      const options = Array.from(
        { length: pick([0, 1, 1, 2, 3, 8, 9]) },
        (_, k) => {
          const option: Record<string, unknown> = {
            id: pick([`o${k}`, `o${k}`, '', 'o0']),
          };
          const record = pick(records);
          if (record !== 'MISSING') option.recordId = record;
          if (rng() < 0.2) option.label = 'Title of a record';
          return option;
        },
      );
      const raw = {
        id: pick(['b1', 'b1', '', 'b'.repeat(65)]),
        label: pick(labels),
        options,
      };
      const block = parseAnswerChoices(raw);
      if (block === undefined) continue;
      kept += 1;
      const namesRecord = block.options.some((o) => o.recordId !== undefined);
      expect(block.label, `seed ${seed} block ${i}`).to.equal(
        namesRecord ? RECORD_CHOICES_LABEL : raw.label,
      );
      expect(JSON.stringify(block), `seed ${seed} block ${i}`).to.not.contain(
        'Title of a record',
      );
    }
    expect(kept, `seed ${seed}: no block kept`).to.be.greaterThan(0);
  });
});
