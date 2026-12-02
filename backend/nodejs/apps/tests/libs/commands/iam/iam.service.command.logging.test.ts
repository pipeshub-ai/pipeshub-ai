import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import http from 'http'
import { AddressInfo } from 'net'
import { HttpMethod } from '../../../../src/libs/enums/http-methods.enum'
import { IAMServiceCommand } from '../../../../src/libs/commands/iam/iam.service.command'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import {
  captureLogRecords,
  inRequestContext,
  LogRecord,
  newRequestId,
  recordsOf,
} from '../../../helpers/log-capture'

const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJ1c2VySWQiOiJ1MSJ9.c2lnbmF0dXJlLXZhbHVl'

describe('IAMServiceCommand logging', () => {
  let server: http.Server
  let origin: string
  let records: LogRecord[]
  let requestId: string

  const label = (record: LogRecord): string => `${record.level}: ${record.message}`
  const mine = (): string[] => recordsOf(records, requestId).map(label)
  // Over the whole capture, not only this request's lines: a secret must not reach any line.
  const leaking = (...secrets: string[]): string[] =>
    records.filter((record) => secrets.some((s) => JSON.stringify(record).includes(s))).map(label)

  before(async () => {
    server = http.createServer((req, res) => {
      if ((req.url ?? '').startsWith('/drop')) {
        req.socket.destroy()
        return
      }
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end('{"ok":true}')
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
  })

  after(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()))
  })

  beforeEach(() => {
    registerUpstreams({ nodejs: [origin] })
    records = captureLogRecords()
    requestId = newRequestId('iam-command-logging')
  })

  afterEach(() => {
    sinon.restore()
    registerUpstreams({})
  })

  const run = (path: string, method: HttpMethod = HttpMethod.POST): Promise<unknown> =>
    inRequestContext(requestId, () =>
      new IAMServiceCommand({
        uri: `${origin}${path}`,
        method,
        headers: { authorization: `Bearer ${TOKEN}` },
        body: method === HttpMethod.GET ? undefined : { password: 'hunter2-do-not-log' },
      }).execute(),
    )

  const failedCallLines = async (method: HttpMethod): Promise<string[]> => {
    let failure: unknown
    try {
      await run('/drop?access_token=query-token-value', method)
    } catch (error) {
      failure = error
    }

    expect(failure).to.be.instanceOf(Error)
    expect(leaking(TOKEN, 'hunter2-do-not-log', 'query-token-value')).to.deep.equal([])
    return mine()
  }

  it('logs a successful call as one call line, without the token, the body or the query', async () => {
    await run('/api/v1/users?token=query-token-value&page=1')

    expect(mine()).to.deep.equal(['debug: upstream.call.end'])
    expect(leaking(TOKEN, 'hunter2-do-not-log', 'query-token-value', 'page=1')).to.deep.equal([])
  })

  // One line per attempt, at WARN: an outage of another service is not our bug.
  it('logs a failed read once per attempt, without the token or the query', async () => {
    expect(await failedCallLines(HttpMethod.GET)).to.deep.equal(Array(3).fill('warning: upstream.call.end'))
  })

  it('logs a failed write once: it is sent once, without the token, the body or the query', async () => {
    expect(await failedCallLines(HttpMethod.POST)).to.deep.equal(['warning: upstream.call.end'])
  })
})
