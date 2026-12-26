import { expect } from 'chai'
import { FakeBackend } from './connectors-http-harness'

// The fake service's reply function may wait on the test's own work before it answers; whatever it does, the
// request under test gets an answer.
describe('FakeBackend replies', () => {
  const backend = new FakeBackend()
  before(() => backend.start())
  after(() => backend.stop())
  beforeEach(() => backend.reset())

  it('answers with what an async reply resolves to', async () => {
    backend.on('POST', '/x', async () => ({ status: 201, body: { ok: true } }))
    const res = await fetch(`${backend.url}/x`, { method: 'POST' })
    expect(res.status).to.equal(201)
    expect(await res.json()).to.deep.equal({ ok: true })
  })

  it('answers 500 when an async reply rejects, instead of leaving the request open', async () => {
    backend.on('POST', '/x', async () => {
      throw new Error('the test write failed')
    })
    const res = await fetch(`${backend.url}/x`, { method: 'POST', signal: AbortSignal.timeout(2000) })
    expect(res.status).to.equal(500)
    expect(await res.json()).to.deep.equal({ detail: 'reply failed' })
  })
})
