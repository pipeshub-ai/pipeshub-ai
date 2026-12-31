import 'reflect-metadata';
import { expect } from 'chai';
import {
  PLAINTEXT_INPUT_FIELDS,
  RunInputSeal,
  type StoredQueryInput,
} from '../../../src/modules/agent-harness/application/run-input-seal';
import { testCipher } from './support/data-protection';

/**
 * A card reply's ids and typed words are the person's content: every run-input copy keeps them sealed, through the one
 * seal both document stores write with, and gives them back as sent where the run is read.
 */
describe('a run input that carries a card reply', () => {
  const TYPED = 'the one from March, typed by the person';
  const input = {
    query: 'User selections:\n1. "Which one?" → Option 2',
    cardAnswers: [
      { questionUuid: 'q-typed-1', optionIds: ['opt-typed-2'], text: TYPED },
    ],
  } as unknown as StoredQueryInput;

  it('is stored with the reply sealed and nothing of it readable', async () => {
    const seal = new RunInputSeal(testCipher());
    const stored = await seal.sealInput('org-1', { runId: 'run-1' }, input);
    expect(stored).to.not.have.property('cardAnswers');
    expect(stored).to.have.property('answersSealed');
    const atRest = JSON.stringify(stored);
    for (const secret of ['q-typed-1', 'opt-typed-2', TYPED])
      expect(atRest, secret).to.not.include(secret);
  });

  it('opens to the reply as it was sent, bound to its run', async () => {
    const seal = new RunInputSeal(testCipher());
    const stored = await seal.sealInput('org-1', { runId: 'run-1' }, input);
    expect(
      await seal.openInput('org-1', { runId: 'run-1' }, stored),
    ).to.deep.equal(input);
  });

  it("refuses the reply moved onto another run's input, though that input's own fields open", async () => {
    const seal = new RunInputSeal(testCipher());
    const first = await seal.sealInput('org-1', { runId: 'run-1' }, input);
    const second = await seal.sealInput('org-1', { runId: 'run-2' }, input);
    // Only the answers move: the second run's query still opens, so a refusal can only be the answers' run binding.
    expect(await seal.openInput('org-1', { runId: 'run-2' }, second)).to.deep.equal(input);
    const moved = { ...second, answersSealed: first.answersSealed };
    let refused = false;
    try {
      await seal.openInput('org-1', { runId: 'run-2' }, moved);
    } catch {
      refused = true;
    }
    expect(refused, 'answers sealed for another run opened').to.equal(true);
  });

  it('is one of the fields the boot migration looks for in plaintext', () => {
    expect(PLAINTEXT_INPUT_FIELDS).to.include('cardAnswers');
  });
});
