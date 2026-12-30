import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import express from 'express'
import http from 'http'
import type { AddressInfo } from 'net'
import { oncePerRunId, useRunClaims } from '../../../../src/modules/enterprise_search/utils/run-claim'
import { InProcessCacheService } from '../../../../src/libs/services/redis.service'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'

const RUN = 'fb9da315-f0bc-44d9-8343-8dfc8090424e'

describe('oncePerRunId', () => {
  let server: http.Server
  let runs: number
  let status: number

  const send = async (body: unknown, user = 'u1'): Promise<{ status: number; text: string }> => {
    const { port } = server.address() as AddressInfo
    const res = await fetch(`http://127.0.0.1:${port}/`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-user': user },
      body: JSON.stringify(body),
    })
    return { status: res.status, text: await res.text() }
  }

  beforeEach(async () => {
    runs = 0
    status = 200
    const app = express()
    app.use(express.json())
    app.use((req, _res, next) => {
      Object.assign(req, { user: { orgId: 'o1', userId: req.header('x-user') } })
      next()
    })
    app.post('/', oncePerRunId((_req, res) => {
      runs += 1
      res.status(status).json({})
      return Promise.resolve()
    }))
    app.use(ErrorMiddleware.handleError())
    server = app.listen(0)
    await new Promise((resolve) => server.once('listening', resolve))
    useRunClaims(new InProcessCacheService())
  })

  afterEach(async () => {
    useRunClaims(undefined)
    sinon.restore()
    await new Promise((resolve) => server.close(resolve))
  })

  it('starts one run for a runId sent twice at once, or again later, and says what to do', async () => {
    const both = await Promise.all([send({ runId: RUN }), send({ runId: RUN.toUpperCase() })])
    expect(both.map((r) => r.status).sort()).to.deep.equal([200, 409])
    expect((await send({ runId: RUN })).text).to.contain('use a new runId')
    expect(runs).to.equal(1)
  })

  it('keeps the id to its caller, and takes requests without one', async () => {
    const all = [await send({ runId: RUN }), await send({ runId: RUN }, 'u2'), await send({}), await send({})]
    expect(all.map((r) => r.status)).to.deep.equal([200, 200, 200, 200])
  })

  it('gives the id of a refused request back', async () => {
    status = 400
    expect((await send({ runId: RUN })).status).to.equal(400)
    status = 200
    expect((await send({ runId: RUN })).status).to.equal(200)
  })

  it('runs the turn when the cache cannot answer', async () => {
    const cache = new InProcessCacheService()
    sinon.stub(cache, 'setIfAbsent').rejects(new Error('down'))
    useRunClaims(cache)
    expect((await send({ runId: RUN })).status).to.equal(200)
  })
})
