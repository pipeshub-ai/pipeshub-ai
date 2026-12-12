import { expect } from 'chai'
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/types'
import { contractClock } from './support/execution-store-contract'
import { inMemoryBackend } from './support/in-memory-backend'

/**
 * The in-memory store releases a claim hold as one of its writers: a control (a cancel of an unchecked run) that has
 * passed its revision check and yields must finish before a release can look at the run, as a transaction orders them.
 */
describe('the in-memory store releases a claim hold one writer at a time', () => {
  it('waits for a write in progress before it releases', async () => {
    const store = inMemoryBackend(contractClock()).executionStore
    let finishWrite: () => void = () => undefined
    // A write in progress, as a control waiting on its fence between its revision check and its write.
    ;(store as unknown as { writes: Promise<unknown> }).writes = new Promise<void>((resolve) => {
      finishWrite = resolve
    })
    let released = false
    const release = store
      .releaseClaimHold({ orgId: 'org', runId: 'run', revision: 0 } as HarnessRun)
      .then(() => {
        released = true
      })
    await new Promise((resolve) => setImmediate(resolve))
    expect(released, 'released while another write was in progress').to.equal(false)
    finishWrite()
    await release
    expect(released).to.equal(true)
  })
})
