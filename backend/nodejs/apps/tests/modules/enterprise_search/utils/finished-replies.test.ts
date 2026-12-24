import { expect } from 'chai'
import { finishedReplies } from '../../../../src/modules/enterprise_search/utils/finished-replies'

interface Case {
  name: string
  parts: Array<{ type: string; content?: string; [field: string]: unknown }>
  /** The places in `parts` the rule keeps, in order. */
  earlier: number[]
}

const CASES: Case[] = [
  {
    name: 'a reply, a message added after it, the last reply',
    parts: [
      { type: 'text', content: 'The story.' },
      { type: 'user_input', content: 'Say only quince.', messageSeq: 1 },
      { type: 'text', content: 'quince', isFinal: true },
    ],
    earlier: [0, 1],
  },
  {
    name: 'a message taken after a step: what was said before the step is no reply, the message stays',
    parts: [
      { type: 'text', content: 'Let me search.' },
      { type: 'tool_call', toolName: 'search', status: 'completed' },
      { type: 'user_input', content: 'Only this year.', messageSeq: 1 },
      { type: 'text', content: 'Three.', isFinal: true },
    ],
    earlier: [2],
  },
  {
    name: 'two messages, a reply after each, with steps between',
    parts: [
      { type: 'reasoning', content: 'Hm.' },
      { type: 'text', content: 'One.' },
      { type: 'user_input', content: 'And two?', messageSeq: 1 },
      { type: 'text', content: 'Looking it up.' },
      { type: 'tool_call', toolName: 'search', status: 'completed' },
      { type: 'text', content: 'Two.' },
      { type: 'user_input', content: 'And three?', messageSeq: 2 },
      { type: 'text', content: 'Three.', isFinal: true },
    ],
    earlier: [1, 2, 5, 6],
  },
  {
    name: 'two messages one after the other share the reply after them',
    parts: [
      { type: 'text', content: 'One.' },
      { type: 'user_input', content: 'And two?', messageSeq: 1 },
      { type: 'user_input', content: 'And three?', messageSeq: 2 },
      { type: 'text', content: 'Two, three.', isFinal: true },
    ],
    earlier: [0, 1, 2],
  },
  {
    name: 'reasoning, a plan or a notice after a reply leaves it the reply',
    parts: [
      { type: 'text', content: 'One.' },
      { type: 'reasoning', content: 'Done?' },
      { type: 'plan' },
      { type: 'notice', code: 'x' },
      { type: 'context_compacted' },
      { type: 'user_input', content: 'And two?', messageSeq: 1 },
      { type: 'text', content: 'Two.', isFinal: true },
    ],
    earlier: [0, 5],
  },
  {
    name: 'a helper, an engine step or an approval is a step',
    parts: [
      { type: 'text', content: 'I will ask a helper.' },
      { type: 'sub_agent', roleName: 'researcher' },
      { type: 'user_input', content: 'Hurry.', messageSeq: 1 },
      { type: 'text', content: 'I will run it.' },
      { type: 'engine_task' },
      { type: 'user_input', content: 'Still there?', messageSeq: 2 },
      { type: 'text', content: 'May I?' },
      { type: 'approval', status: 'approved' },
      { type: 'user_input', content: 'Yes.', messageSeq: 3 },
      { type: 'text', content: 'Done.', isFinal: true },
    ],
    earlier: [2, 5, 8],
  },
  {
    name: 'an empty text is no reply and takes the place of none',
    parts: [
      { type: 'text', content: 'One.' },
      { type: 'text', content: ' ' },
      { type: 'user_input', content: 'And two?', messageSeq: 1 },
      { type: 'text', content: '' },
      { type: 'user_input', content: 'Hello?', messageSeq: 2 },
      { type: 'text', content: 'Two.', isFinal: true },
    ],
    earlier: [0, 2, 4],
  },
  {
    name: 'a message the run never took is not added to it',
    parts: [
      { type: 'text', content: 'One.', isFinal: true },
      { type: 'user_input', content: 'And two?', messageSeq: 1, consumed: false },
    ],
    earlier: [],
  },
  {
    name: 'no message added: nothing earlier',
    parts: [
      { type: 'text', content: 'Let me search.' },
      { type: 'tool_call', toolName: 'search', status: 'completed' },
      { type: 'text', content: 'One.', isFinal: true },
    ],
    earlier: [],
  },
]

describe('finishedReplies: the replies a run finished before its last one', () => {
  for (const c of CASES) {
    it(c.name, () => {
      expect(finishedReplies(c.parts).map((part) => c.parts.indexOf(part))).to.deep.equal(c.earlier)
    })
  }
})
