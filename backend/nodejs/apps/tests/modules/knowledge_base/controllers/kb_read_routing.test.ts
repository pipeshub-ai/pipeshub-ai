import 'reflect-metadata'
import { expect } from 'chai'
import http from 'http'
import { AddressInfo } from 'net'
import { readKnowledgeHub } from '../../../../src/modules/knowledge_base/controllers/kb_controllers'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'

// Real sockets: the read service's port refusing the connection, as when it is not started or restarting.
describe('readKnowledgeHub over real sockets', () => {
  let connector: http.Server
  let readService: http.Server
  const hits: string[] = []
  const base = (s: http.Server): string => `http://127.0.0.1:${(s.address() as AddressInfo).port}`
  const serve = (name: string): Promise<http.Server> =>
    new Promise((resolve) => {
      const s = http.createServer((req, res) => {
        hits.push(`${name} ${req.url}`)
        res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ from: name }))
      })
      s.listen(0, '127.0.0.1', () => resolve(s))
    })

  beforeEach(async () => {
    hits.length = 0
    connector = await serve('connector')
    readService = await serve('kh_read')
  })
  afterEach(async () => {
    registerUpstreams({})
    await new Promise((r) => connector.close(r))
    if (readService.listening) await new Promise((r) => readService.close(r))
  })

  it('reads from the read service while it answers, and from the connector service once its port refuses', async () => {
    const appConfig = { connectorBackend: base(connector), khReadBackend: base(readService) }
    registerUpstreams({ connector: [appConfig.connectorBackend], kh_read: [appConfig.khReadBackend] })
    const path = '/api/v1/knowledge-hub/nodes?limit=5'

    expect((await readKnowledgeHub(appConfig, path, {})).data).to.deep.equal({ from: 'kh_read' })
    await new Promise((r) => readService.close(r))
    expect((await readKnowledgeHub(appConfig, path, {})).data).to.deep.equal({ from: 'connector' })

    expect(hits).to.deep.equal([`kh_read ${path}`, `connector ${path}`])
  })

  it('ends a read whose client left, and sends it nowhere else', async () => {
    const appConfig = { connectorBackend: base(connector), khReadBackend: base(readService) }
    registerUpstreams({ connector: [appConfig.connectorBackend], kh_read: [appConfig.khReadBackend] })
    const client = new AbortController()
    readService.removeAllListeners('request')
    const closed = new Promise((r) => {
      readService.on('request', (_req, res) => {
        res.on('close', r) // a slow read: it never answers
        client.abort()
      })
    })

    const failure = await readKnowledgeHub(appConfig, '/api/v1/knowledge-hub/nodes', {}, client.signal).catch((e) => e)

    await closed
    expect(failure.name).to.equal('AbortError')
    expect(hits).to.deep.equal([])
  })
})
