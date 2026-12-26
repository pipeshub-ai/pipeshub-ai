import { expect } from 'chai'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { finishedReplies } from '../../../../src/modules/enterprise_search/utils/finished-replies'

interface Case {
  name: string
  parts: Array<{ type: string; content?: string; [field: string]: unknown }>
  /** The places in `parts` the rule keeps, in order. */
  earlier: number[]
}

/** The cases the worker's transcript is held to as well (`test_finished_replies.py`). */
const VECTORS = path.resolve(__dirname, '../../../../../../../contracts/harness/vectors/finished-replies.json')
const CASES = (JSON.parse(readFileSync(VECTORS, 'utf8')) as { cases: Case[] }).cases

describe('finishedReplies: the replies a run finished before its last one', () => {
  for (const c of CASES) {
    it(c.name, () => {
      expect(finishedReplies(c.parts).map((part) => c.parts.indexOf(part))).to.deep.equal(c.earlier)
    })
  }
})
