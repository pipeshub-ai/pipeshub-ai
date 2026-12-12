import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Kind, turnWorld, worldAppConfig } from '../helpers/turn-world'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'
import { drainRuns, resetActiveRunsForTests } from '../../../../src/modules/enterprise_search/utils/active-runs'

const KINDS: Kind[] = ['chat', 'agent']

describe('a regenerate that finishes while the server drains', () => {
  beforeEach(() => {
    resetActiveRunsForTests()
    registerAppUpstreams(worldAppConfig)
  })
  afterEach(() => {
    resetActiveRunsForTests()
    registerUpstreams({})
    sinon.restore()
  })

  for (const kind of KINDS) {
    it(`${kind}: holds the drain until its answer is saved and its last frame written`, async () => {
      const w = turnWorld({})
      const turn = await w.startRegenerate('A', kind)
      // What the stream held when the drain let go: a drain that ends before this cuts the answer's last frame.
      let atRelease: { finished: number; ended: boolean } | undefined
      const drain = drainRuns(5_000).then(() => {
        atRelease = { finished: turn.res.eventsOf('RUN_FINISHED').length, ended: turn.res.writableEnded }
      })

      await w.answerStream('Regenerated.')
      await turn.res.ended
      await drain

      expect(atRelease).to.deep.equal({ finished: 1, ended: true })
      expect(w.rows(kind).find((r) => r.messageType === 'bot_response')?.content).to.equal('Regenerated.')
    })
  }
})
