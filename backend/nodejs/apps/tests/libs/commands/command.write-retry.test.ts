import 'reflect-metadata'
import { expect } from 'chai'
import http from 'node:http'
import { AddressInfo } from 'node:net'
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command'
import { ConfigurationManagerServiceCommand } from '../../../src/libs/commands/configuration_manager/cm.service.command'
import { ConnectorServiceCommand } from '../../../src/libs/commands/connector_service/connector.service.command'
import { IAMServiceCommand } from '../../../src/libs/commands/iam/iam.service.command'
import { StorageServiceCommand } from '../../../src/libs/commands/storage_service/storage.service.command'
import { HttpMethod } from '../../../src/libs/enums/http-methods.enum'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'

// The service applies the request, then the connection drops before its answer, so fetch throws.
// BaseCommand.fetchWithRetry must not send a write again (it may be applied twice); a read may be resent.
describe('a service command whose connection drops after the service read the request', () => {
  let server: http.Server
  let origin: string
  let received: string[]

  before(async () => {
    server = http.createServer((req, res) => {
      req.resume()
      req.on('end', () => {
        received.push(`${req.method ?? ''} ${req.url ?? ''}`)
        // The first request is "applied" and its connection reset; later ones are answered.
        if (received.length === 1) return void req.socket.destroy()
        res.writeHead(200, { 'content-type': 'application/json' }).end('{}')
      })
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
  })

  beforeEach(() => {
    received = []
    registerUpstreams({ svc: [origin] })
  })

  afterEach(() => registerUpstreams({}))

  after(async () => {
    server.closeAllConnections()
    await new Promise<void>((resolve) => server.close(() => resolve()))
  })

  const body = (method: HttpMethod) => (method === HttpMethod.GET ? undefined : { a: 1 })

  const commands = {
    AIServiceCommand: (method: HttpMethod) =>
      new AIServiceCommand({ uri: `${origin}/x`, method, headers: {}, body: body(method) }),
    ConfigurationManagerServiceCommand: (method: HttpMethod) =>
      new ConfigurationManagerServiceCommand({ uri: `${origin}/x`, method, headers: {}, body: body(method) }),
    ConnectorServiceCommand: (method: HttpMethod) =>
      new ConnectorServiceCommand({ uri: `${origin}/x`, method, headers: {}, body: body(method) }),
    IAMServiceCommand: (method: HttpMethod) =>
      new IAMServiceCommand({ uri: `${origin}/x`, method, headers: {}, body: body(method) }),
    StorageServiceCommand: (method: HttpMethod) =>
      new StorageServiceCommand({ uri: `${origin}/x`, method, headers: {}, body: body(method) }),
  }

  const settle = (p: Promise<unknown>): Promise<string> =>
    p.then(
      () => 'answered',
      (error: unknown) => `threw ${(error as Error).name}`,
    )

  for (const [name, build] of Object.entries(commands)) {
    for (const method of [HttpMethod.POST, HttpMethod.PUT, HttpMethod.PATCH, HttpMethod.DELETE]) {
      it(`${name}: a ${method} is sent once and its failure reaches the caller`, async () => {
        const outcome = await settle(build(method).execute())

        expect(received, 'requests the service received').to.deep.equal([`${method} /x`])
        expect(outcome).to.equal('threw TypeError')
      })
    }

    it(`${name}: a GET is still retried and recovers`, async () => {
      const outcome = await settle(build(HttpMethod.GET).execute())

      expect(received).to.deep.equal(['GET /x', 'GET /x'])
      expect(outcome).to.equal('answered')
    })
  }

  it('ConnectorServiceCommand.executeStream: a POST is sent once', async () => {
    const outcome = await settle(commands.ConnectorServiceCommand(HttpMethod.POST).executeStream())

    expect(received).to.deep.equal(['POST /x'])
    expect(outcome).to.equal('threw TypeError')
  })
})
