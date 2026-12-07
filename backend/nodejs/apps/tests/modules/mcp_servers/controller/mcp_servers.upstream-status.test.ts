import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import {
  getMcpInstanceTools,
  getMcpOAuthAuthorizationUrl,
} from '../../../../src/modules/mcp_servers/controller/mcp_servers.controller'

// What the browser gets for each answer Python's MCP routes send, through the real error mapping and middleware.
async function answerFor(
  python: { statusCode: number; data: unknown },
  factory: (appConfig: any) => any = getMcpInstanceTools,
): Promise<{ status: number; body: any }> {
  sinon.stub(connectorUtils, 'executeConnectorCommand').resolves(python as any)
  const req: any = {
    headers: { authorization: 'Bearer t' },
    params: { instanceId: 'inst-1' },
    query: {},
    body: {},
    user: { userId: 'user-1', orgId: 'org-1' },
    context: { requestId: 'req-1' },
  }
  const sent: { status: number; body: any } = { status: 0, body: undefined }
  const res: any = {
    headersSent: false,
    setHeader: sinon.stub(),
    status(code: number) { sent.status = code; return res },
    json(body: unknown) { sent.body = body; return res },
  }
  let forwarded: Error | undefined
  await factory({ connectorBackend: 'http://connector:8088' })(req, res, (e?: Error) => { forwarded = e })
  if (forwarded) ErrorMiddleware.handleError()(forwarded, req, res, sinon.stub())
  return sent
}

describe('mcp_servers controller: what an upstream failure reaches the browser as', () => {
  afterEach(() => sinon.restore())

  it('passes a 502 (the MCP server failed) on as a 502 with its reason', async () => {
    const detail = "We couldn't load this MCP server's tools. Please try again; if it keeps failing, contact your admin."
    const { status, body } = await answerFor({ statusCode: 502, data: { detail } })

    expect(status).to.equal(502)
    expect(body.error.message).to.equal(detail)
  })

  it('passes a coded 502 on with its message and its reasonCode', async () => {
    const message = "We couldn't load this MCP server's tools. Please try again; if it keeps failing, contact your admin."
    const { status, body } = await answerFor({ statusCode: 502, data: { detail: { reasonCode: 'unreachable', message } } })

    expect(status).to.equal(502)
    expect(body.error.message).to.equal(message)
    expect(body.error.reasonCode).to.equal('unreachable')
  })

  it('passes a 504 (the MCP server timed out) on as a 504', async () => {
    const { status, body } = await answerFor({ statusCode: 504, data: { detail: "The MCP server didn't answer in time." } })

    expect(status).to.equal(504)
    expect(body.error.message).to.match(/MCP server/)
  })

  // Only reader-written sentences reach the browser; any other upstream text is replaced.
  it('keeps the 502 but not words that are not on the reader-written allowlist', async () => {
    const { status, body } = await answerFor({ statusCode: 502, data: { detail: 'MCP runner refused: runner_unpinned' } })

    expect(status).to.equal(502)
    expect(body.error.message).to.not.include('runner_unpinned')
    expect(body.error.message).to.match(/MCP server/)
  })

  it('passes a 403 for a blocked address on with its reason', async () => {
    const detail =
      "This MCP server's address points to a private or internal network and is blocked. Ask an admin to change the server URL."
    const { status, body } = await answerFor({ statusCode: 403, data: { detail } })

    expect(status).to.equal(403)
    expect(body.error.message).to.equal(detail)
  })

  it('passes a 502 from a sign-in route on too, with its words', async () => {
    const detail =
      'Dynamic client registration with the OAuth provider failed. Ask an administrator to configure a static OAuth app instead.'
    const { status, body } = await answerFor({ statusCode: 502, data: { detail } }, getMcpOAuthAuthorizationUrl)

    expect(status).to.equal(502)
    expect(body.error.message).to.equal(detail)
  })

  it('keeps a 502 with no reason a 502, in plain words', async () => {
    const { status, body } = await answerFor({ statusCode: 502, data: {} })

    expect(status).to.equal(502)
    expect(body.error.message).to.match(/MCP server/)
  })

  it("still answers the service's own 500 with the gateway's plain sentence, not Python's words", async () => {
    const { status, body } = await answerFor({ statusCode: 500, data: { detail: 'Traceback: KeyError at 10.0.0.4' } })

    expect(status).to.equal(502)
    expect(body.error.message).to.not.include('10.0.0.4')
    expect(body.error.reasonCode).to.equal(undefined)
  })
})
