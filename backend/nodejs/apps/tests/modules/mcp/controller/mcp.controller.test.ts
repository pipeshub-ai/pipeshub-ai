import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { createMockRequest, createMockResponse, createMockNext, createAuthenticatedRequest } from '../../../helpers/mock-request'
import { createMockAppConfig } from '../../../helpers/fixtures/config.fixture'
import { Logger } from '../../../../src/libs/services/logger.service'
import { useTelemetryPlugin } from '../../../helpers/telemetry-plugin'
import { eventBuffer } from '../../../../src/plugins/telemetry/event-buffer'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'
import { isMcpRelay, MCP_RELAY_HEADER, relayKey } from '../../../../src/libs/middlewares/mcp-relay'
import {
  HEADER_CHANNEL,
  currentChannel,
  runWithRequestContext,
} from '../../../../src/libs/context/request-context'
import { classifyCaller } from '../../../../src/libs/utils/request-client.utils'
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'

// The controller is imported AFTER mock-mcp-global.ts has patched require.cache
// for @pipeshub-ai/mcp/* and @modelcontextprotocol/sdk, so all ESM deps resolve
// to our fakes.
// Load a fresh copy: a parallel worker may already hold one built while another
// file had Logger.getInstance stubbed, and its logger would bypass Logger.prototype.
const CONTROLLER_PATH = require.resolve('../../../../src/modules/mcp/controller/mcp.controller')
delete require.cache[CONTROLLER_PATH]
const { handleMCPRequest } = require(CONTROLLER_PATH) as typeof import('../../../../src/modules/mcp/controller/mcp.controller')
import { CODE_GRAPH_INSTRUCTIONS, CODE_GRAPH_TOOL_NAMES } from '../../../../src/modules/mcp/code-graph.tools'
import { McpToolCatalog } from '../../../../src/modules/mcp/tool-catalog'
import * as entityTools from '../../../../src/modules/mcp/entity.tools'
import * as agentCallRecorder from '../../../../src/libs/middlewares/agent-call-hooks'
import path from 'path'
import { DEFAULT_BRAND, setBrandResolver } from '../../../../src/libs/branding'
import { registerUpstreams } from '../../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../../src/modules/tokens_manager/config/config'

// Cached module references — we mutate these exports per-test so the controller
// picks up our stubs (it destructures from the same object on every request).
const mcpServerExports = require.cache[
  require.resolve('@pipeshub-ai/mcp/esm/mcp-server/server.js')
]!.exports
const mcpCoreExports = require.cache[
  require.resolve('@pipeshub-ai/mcp/esm/core.js')
]!.exports
const sdkTransportExports = require.cache[
  require.resolve('@modelcontextprotocol/sdk/server/streamableHttp.js')
]!.exports
const oauthScopesExports = require.cache[
  require.resolve('@pipeshub-ai/mcp/esm/mcp-server/oauth-scopes.js')
]!.exports

describe('MCP Controller — handleMCPRequest', () => {
  let appConfig: any

  // Save originals so we can restore after each test
  let origCreateMCPServer: any
  let origPipeshubCore: any
  let origTransport: any

  beforeEach(() => {
    appConfig = createMockAppConfig()
    registerAppUpstreams(appConfig)

    // Preserve originals
    origCreateMCPServer = mcpServerExports.createMCPServer
    origPipeshubCore = mcpCoreExports.PipeshubCore
    origTransport = sdkTransportExports.StreamableHTTPServerTransport
  })

  afterEach(() => {
    // Restore original mocks
    mcpServerExports.createMCPServer = origCreateMCPServer
    mcpCoreExports.PipeshubCore = origPipeshubCore
    sdkTransportExports.StreamableHTTPServerTransport = origTransport
    sinon.restore()
    registerUpstreams({})
  })

  it('pins the public tools instead of trusting future SDK defaults', async () => {
    const create = sinon.stub().returns({ server: { connect: sinon.stub().resolves() } })
    mcpServerExports.createMCPServer = create
    await handleMCPRequest(appConfig)(
      createMockRequest({ headers: { authorization: 'Bearer test' }, body: {} }),
      createMockResponse() as any,
      createMockNext(),
    )
    expect(create.firstCall.args[0].allowedTools).to.deep.equal([
      'pipeshub_sources', 'pipeshub_chat', 'pipeshub_search',
      'pipeshub_download_record', 'pipeshub_get_record_content',
      'pipeshub_directory', 'pipeshub_agents',
      // What @pipeshub-ai/mcp 4.10.0 (main's version) adds: its tool-names.js lists these.
      'pipeshub_add_web_source', 'pipeshub_connect_source', 'pipeshub_create_collection',
      'pipeshub_indexing_status', 'pipeshub_preview_record', 'pipeshub_show_citations', 'pipeshub_upload',
    ])
    expect(create.firstCall.args[0].dynamic).to.equal(false)
  })

  describe('server icons', () => {
    afterEach(() => setBrandResolver(() => DEFAULT_BRAND))

    const servedInfo = async () => {
      const sdkServer: any = { _serverInfo: { name: 'pipeshub-mcp', version: '1' } }
      mcpServerExports.createMCPServer = sinon.stub().returns({ server: { server: sdkServer, connect: sinon.stub().resolves() } })
      await handleMCPRequest({ ...appConfig, oauthIssuer: 'https://app.example.com' })(
        createMockRequest({ headers: { authorization: 'Bearer test' }, body: {} }),
        createMockResponse() as any,
        createMockNext(),
      )
      return sdkServer._serverInfo
    }

    it('names the PNG and SVG icons on our own origin, keeping the server name', async () => {
      const info = await servedInfo()
      expect(info.name).to.equal('pipeshub-mcp')
      expect(info.icons).to.deep.equal([
        { src: 'https://app.example.com/icon-256.png', mimeType: 'image/png', sizes: ['256x256'] },
        { src: 'https://app.example.com/icon.svg', mimeType: 'image/svg+xml', sizes: ['any'] },
      ])
    })

    it('offers only the custom icon where the install has its own', async () => {
      setBrandResolver(() => ({ ...DEFAULT_BRAND, hasCustomFavicon: true }))
      expect((await servedInfo()).icons.map((i: any) => i.src)).to.deep.equal(['https://app.example.com/icon.svg'])
    })

    it('answers a real SDK initialize with the icons', async () => {
      const { Server } = require('@modelcontextprotocol/sdk/server/index.js')
      const { InMemoryTransport } = require('@modelcontextprotocol/sdk/inMemory.js')
      const sdkServer = new Server({ name: 'pipeshub-mcp', version: '1' }, { capabilities: {} })
      mcpServerExports.createMCPServer = sinon.stub().returns({ server: { server: sdkServer, connect: sinon.stub().resolves() } })
      await handleMCPRequest({ ...appConfig, oauthIssuer: 'https://app.example.com' })(
        createMockRequest({ headers: { authorization: 'Bearer test' }, body: {} }),
        createMockResponse() as any,
        createMockNext(),
      )
      const [client, server] = InMemoryTransport.createLinkedPair()
      const answered = new Promise<any>((resolve) => { client.onmessage = resolve })
      await sdkServer.connect(server)
      await client.start()
      await client.send({
        jsonrpc: '2.0', id: 1, method: 'initialize',
        params: { protocolVersion: '2025-11-25', capabilities: {}, clientInfo: { name: 'c', version: '1' } },
      })
      const { result } = await answered
      await sdkServer.close()
      expect(result.serverInfo.icons[0].src).to.equal('https://app.example.com/icon-256.png')
    })
  })

  it('C-5: marks the SDK\'s requests as the MCP surface; the caller\'s bearer is unchanged', async () => {
    const create = sinon.stub().returns({ server: { connect: sinon.stub().resolves() } })
    mcpServerExports.createMCPServer = create
    let options: any
    mcpCoreExports.PipeshubCore = function PipeshubCore(opts: any) {
      options = opts
    }
    await handleMCPRequest(appConfig)(
      createMockRequest({ headers: { authorization: 'Bearer caller-pat' }, body: {} }),
      createMockResponse() as any,
      createMockNext(),
    )
    create.firstCall.args[0].getSDK()
    expect(options.security).to.deep.equal({ bearerAuth: 'caller-pat' })
    // The SDK builds on its server URL; the hook may point the request back at the loopback API (main #5581's public links).
    let request = new Request(`${String(options.serverURL)}/conversations/stream`, { method: 'POST' })
    for (const hook of options.httpClient.hooks) request = hook(request) ?? request
    expect(request.headers.get('x-pipeshub-surface')).to.equal('mcp')
  })

  // =========================================================================
  // Activation events
  // =========================================================================
  describe('activation events', () => {
    useTelemetryPlugin()

    // `clientInfo` is what the server reports once it has accepted initialize.
    const arm = (clientInfo?: { name: string; version: string }) => {
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: { getClientVersion: () => clientInfo } },
      })
      eventBuffer.drain()
    }
    const accepted = { name: 'claude-code', version: '2.1.0' }
    const patUser = {
      userId: 'user-1', orgId: 'org-1', email: 'dev@example.com',
      isOAuth: true, oauthClientId: 'pat-system:org-1',
    }
    const initializeRequest = (params: Record<string, unknown>) =>
      createMockRequest({ user: patUser, body: { jsonrpc: '2.0', id: 1, method: 'initialize', params } })

    it('records mcp_connected once the server has accepted initialize', async () => {
      arm(accepted)
      let servedBeforeRecorded = false
      sdkTransportExports.StreamableHTTPServerTransport = class {
        async handleRequest() {
          servedBeforeRecorded = eventBuffer.size() === 0
        }
      }
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(initializeRequest({ clientInfo: { name: 'claude-code', version: '2.1.0' } }), res as any, createMockNext())

      expect(servedBeforeRecorded).to.be.true
      const events = eventBuffer.drain()
      expect(events).to.have.length(1)
      expect(events[0]!.event).to.equal('mcp_connected')
      expect(events[0]!.props).to.deep.equal({
        orgId: 'org-1', userId: 'user-1', domain: 'example.com',
        auth_type: 'pat', client_name: 'claude-code', client_version: '2.1.0',
      })
    })

    it('does not record mcp_connected when the server refuses initialize with a JSON-RPC error', async () => {
      // The SDK answers a schema-invalid initialize with HTTP 200 and an error body.
      arm(undefined)
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(initializeRequest({}), res as any, createMockNext())

      expect(eventBuffer.drain()).to.have.length(0)
    })

    it('does not record mcp_connected when the transport refuses initialize', async () => {
      arm(accepted)
      const res = { ...createMockResponse(), statusCode: 406 }
      await handleMCPRequest(appConfig)(initializeRequest({}), res as any, createMockNext())

      expect(eventBuffer.drain()).to.have.length(0)
    })

    it('never puts the address itself into an event', async () => {
      arm(accepted)
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(initializeRequest({}), res as any, createMockNext())

      const serialised = JSON.stringify(eventBuffer.drain())
      expect(serialised).to.include('example.com')
      expect(serialised).to.not.include('dev@example.com')
    })

    const toolCallRequest = () =>
      createMockRequest({
        user: { ...patUser, oauthClientId: 'some-oauth-app' },
        body: { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'pipeshub_search', arguments: { query: 'confidential plan' } } },
      })

    it('records mcp_tool_called with the tool name only, never its arguments', async () => {
      arm()
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(toolCallRequest(), res as any, createMockNext())

      const events = eventBuffer.drain()
      expect(events).to.have.length(1)
      expect(events[0]!.event).to.equal('mcp_tool_called')
      expect(events[0]!.props?.tool).to.equal('pipeshub_search')
      expect(events[0]!.props?.auth_type).to.equal('oauth')
      expect(JSON.stringify(events[0])).to.not.include('confidential plan')
    })

    it('tags each event with the OAuth client, the User-Agent product and our channel', async () => {
      arm()
      const req = toolCallRequest()
      req.headers = { 'user-agent': 'claude-code/2.1.0 (darwin; arm64) node/22', 'x-pipeshub-channel': 'claude-code-plugin' }
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(req, res as any, createMockNext())

      expect(eventBuffer.drain()[0]!.props).to.include({
        oauth_client_id: 'some-oauth-app',
        user_agent: 'claude-code/2.1.0',
        channel: 'claude-code-plugin',
      })
    })

    it('drops a channel or User-Agent that is not a plain token, and never tags a PAT with its client id', async () => {
      arm(accepted)
      const req = initializeRequest({})
      req.headers = { 'user-agent': '<script>', 'x-pipeshub-channel': 'Evil Channel; drop' }
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(req, res as any, createMockNext())

      const props = eventBuffer.drain()[0]!.props ?? {}
      expect(props).to.not.have.any.keys('user_agent', 'channel', 'oauth_client_id')
    })

    it('never records an address or a path as the User-Agent', async () => {
      for (const ua of ['alice@example.com', 'client/1.0/home/alice']) {
        arm()
        const req = toolCallRequest()
        req.headers = { 'user-agent': ua }
        const res = { ...createMockResponse(), statusCode: 200 }
        await handleMCPRequest(appConfig)(req, res as any, createMockNext())
        expect(eventBuffer.drain()[0]!.props).to.not.have.property('user_agent')
      }
    })

    it('does not tag a service token with its internal client id', async () => {
      arm()
      const req = toolCallRequest()
      req.user = { ...patUser, oauthClientId: 'svc-system:org-1' }
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(req, res as any, createMockNext())
      const props = eventBuffer.drain()[0]!.props ?? {}
      expect(props.auth_type).to.equal('oauth')
      expect(props).to.not.have.property('oauth_client_id')
    })

    it('records mcp_tool_called only after the transport has served the request', async () => {
      arm()
      let servedBeforeRecorded = false
      sdkTransportExports.StreamableHTTPServerTransport = class {
        async handleRequest() {
          servedBeforeRecorded = eventBuffer.size() === 0
        }
      }
      const res = { ...createMockResponse(), statusCode: 200 }
      await handleMCPRequest(appConfig)(toolCallRequest(), res as any, createMockNext())

      expect(servedBeforeRecorded).to.be.true
      expect(eventBuffer.drain().map((e) => e.event)).to.deep.equal(['mcp_tool_called'])
    })

    it('does not count a tool call the transport could not serve', async () => {
      arm()
      sdkTransportExports.StreamableHTTPServerTransport = class {
        async handleRequest() { throw new Error('transport down') }
      }
      const next = createMockNext()
      await handleMCPRequest(appConfig)(toolCallRequest(), { ...createMockResponse(), statusCode: 200 } as any, next)

      expect(next.calledOnce).to.be.true
      expect(eventBuffer.drain()).to.have.length(0)
    })

    it('does not count a tool call answered with an HTTP error', async () => {
      arm()
      sdkTransportExports.StreamableHTTPServerTransport = class {
        async handleRequest() { /* the transport wrote a 4xx itself */ }
      }
      await handleMCPRequest(appConfig)(toolCallRequest(), { ...createMockResponse(), statusCode: 406 } as any, createMockNext())

      expect(eventBuffer.drain()).to.have.length(0)
    })

    it('records nothing for other JSON-RPC methods', async () => {
      arm()
      const req = createMockRequest({
        user: patUser,
        body: { jsonrpc: '2.0', id: 3, method: 'tools/list' },
      })
      await handleMCPRequest(appConfig)(req, createMockResponse() as any, createMockNext())
      expect(eventBuffer.drain()).to.have.length(0)
    })
  })

  // =========================================================================
  // Curried function shape
  // =========================================================================
  describe('function shape', () => {
    it('should return a handler function when called with appConfig', () => {
      const handler = handleMCPRequest(appConfig)
      expect(handler).to.be.a('function')
    })

    it('should return an async function (returns promise)', async () => {
      const handler = handleMCPRequest(appConfig)
      const req = createMockRequest({ headers: { authorization: 'Bearer tok' }, body: {} })
      const res = createMockResponse()
      const next = createMockNext()
      const result = handler(req, res as any, next)
      expect(result).to.be.instanceOf(Promise)
      await result
    })
  })

  // =========================================================================
  // Token extraction
  // =========================================================================
  describe('code-graph tools', () => {
    let fetchStub: sinon.SinonStub
    let registered: string[]
    let connectedAfter: number
    let sdkServer: { _instructions?: string }

    beforeEach(() => {
      fetchStub = sinon.stub(globalThis, 'fetch')
      registered = []
      connectedAfter = -1
      sdkServer = { _instructions: 'Documents.' }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: {
          registerTool: (name: string) => { registered.push(name) },
          connect: sinon.stub().callsFake(async () => { connectedAfter = registered.length }),
          server: sdkServer,
        },
      })
      sdkTransportExports.StreamableHTTPServerTransport = class {
        async handleRequest() {}
      }
    })

    const repos = (list: unknown[]) =>
      new Response(JSON.stringify({ repos: list }), {
        status: 200, headers: { 'content-type': 'application/json' },
      })
    // A distinct user per test: the repo check is cached per caller.
    const serve = async (userId: string, body: unknown, user: Record<string, unknown> = {}, query: Record<string, string> = {}) => {
      const req = createMockRequest({
        headers: { authorization: 'Bearer t' },
        user: { userId, orgId: 'org-1', ...user },
        body,
        query,
      })
      await handleMCPRequest(appConfig)(req, createMockResponse() as any, createMockNext())
    }
    const list = { jsonrpc: '2.0', id: 1, method: 'tools/list' }

    it('registers them before connecting when the caller can read a repo', async () => {
      fetchStub.resolves(repos([{ repo: 'acme/shop' }]))
      await serve('cg-has-repo', list)

      expect(registered).to.deep.equal([...CODE_GRAPH_TOOL_NAMES])
      expect(connectedAfter).to.equal(registered.length)
      expect(fetchStub.firstCall.args[0]).to.match(/\/api\/v1\/code-graph\/repos$/)
    })

    it('leaves them out when the caller can read no repo', async () => {
      fetchStub.resolves(repos([]))
      await serve('cg-no-repo', list)
      expect(registered).to.deep.equal([])
    })

    it('asks again for another token of the same user, whose knowledge limit may differ', async () => {
      fetchStub.onFirstCall().resolves(repos([]))
      fetchStub.onSecondCall().resolves(repos([{ repo: 'acme/shop' }]))
      await serve('cg-two-tokens', list)
      expect(registered).to.deep.equal([])
      const req = createMockRequest({
        headers: { authorization: 'Bearer other' },
        user: { userId: 'cg-two-tokens', orgId: 'org-1' },
        body: list,
      })
      await handleMCPRequest(appConfig)(req, createMockResponse() as any, createMockNext())
      expect(registered).to.deep.equal([...CODE_GRAPH_TOOL_NAMES])
    })

    it('leaves them out for an OAuth token without code:read, without asking', async () => {
      await serve('cg-no-scope', list, { isOAuth: true, oauthScopes: ['semantic:read', 'connector:read'] })
      expect(registered.filter((name) => name.startsWith('pipeshub_code_'))).to.deep.equal([])
      expect(fetchStub.getCalls().some((c) => /\/code-graph\/repos$/.test(String(c.args[0])))).to.equal(false)
    })

    it('registers them for an OAuth token with code:read', async () => {
      fetchStub.resolves(repos([{ repo: 'acme/shop' }]))
      await serve('cg-scoped', list, { isOAuth: true, oauthScopes: ['code:read'] })
      expect(registered).to.deep.equal([...CODE_GRAPH_TOOL_NAMES])
    })

    it('registers them for a call to a code tool', async () => {
      fetchStub.resolves(repos([{ repo: 'acme/shop' }]))
      await serve('cg-call', { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'pipeshub_code_read' } })
      expect(registered).to.deep.equal([...CODE_GRAPH_TOOL_NAMES])
    })

    it('names the code tools in the instructions when the caller can read a repo', async () => {
      fetchStub.resolves(repos([{ repo: 'acme/shop' }]))
      await serve('cg-init', { jsonrpc: '2.0', id: 1, method: 'initialize', params: {} })
      expect(sdkServer._instructions).to.equal('Documents.' + CODE_GRAPH_INSTRUCTIONS)
    })

    it('sends only the code tools and their instructions for ?tools=code', async () => {
      const docTool = { remove: sinon.stub() }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: {
          _registeredTools: { pipeshub_search: docTool },
          registerTool: (name: string) => { registered.push(name) },
          connect: sinon.stub().resolves(),
          server: sdkServer,
        },
      })
      fetchStub.resolves(repos([{ repo: 'acme/shop' }]))
      await serve('cg-code-only', { jsonrpc: '2.0', id: 1, method: 'initialize', params: {} }, {}, { tools: 'code' })
      expect(docTool.remove.calledOnce).to.equal(true)
      expect(registered).to.deep.equal([...CODE_GRAPH_TOOL_NAMES])
      expect(sdkServer._instructions).to.equal(CODE_GRAPH_INSTRUCTIONS.trimStart())
    })

    it('keeps document tools callable in a ?tools=code batch that calls one', async () => {
      const docTool = { remove: sinon.stub() }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: {
          _registeredTools: { pipeshub_search: docTool },
          registerTool: (name: string) => { registered.push(name) },
          connect: sinon.stub().resolves(),
          server: sdkServer,
        },
      })
      fetchStub.resolves(repos([{ repo: 'acme/shop' }]))
      await serve('cg-code-only-batch', [
        { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'pipeshub_code_read' } },
        { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'pipeshub_search' } },
      ], {}, { tools: 'code' })
      expect(docTool.remove.called).to.equal(false)
      expect(registered).to.deep.equal([...CODE_GRAPH_TOOL_NAMES])
    })

    it('leaves the instructions alone when the caller can read no repo', async () => {
      fetchStub.resolves(repos([]))
      await serve('cg-init-none', { jsonrpc: '2.0', id: 1, method: 'initialize', params: {} })
      expect(sdkServer._instructions).to.equal('Documents.')
    })

    it('does not check repos for requests that cannot reach a code tool', async () => {
      await serve('cg-other', { jsonrpc: '2.0', id: 1, method: 'ping' })
      await serve('cg-other', { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'pipeshub_search' } })
      expect(fetchStub.called).to.equal(false)
      expect(registered).to.deep.equal([])
    })
  })

  describe('entity tools', () => {
    let fetchStub: sinon.SinonStub
    let registered: Record<string, any>
    let sdkServer: { _instructions?: string }

    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
    const ALL = {
      entitySearch: true, entityRecords: true, namedEntities: true, coMentions: true,
      recordsByValue: true, recordsByEntities: true, recordsByPerson: true,
    }
    const NONE_BUT_PEOPLE = {
      entitySearch: false, entityRecords: false, namedEntities: false, coMentions: false,
      recordsByValue: false, recordsByEntities: false, recordsByPerson: true,
    }
    // The code tools ask /code-graph/repos; answer that with no repo so only entity tools mount.
    const answer = (caps: unknown, capsStatus = 200) =>
      fetchStub.callsFake(async (url: string) =>
        /\/code-graph\/repos$/.test(url) ? json({ repos: [] }) : json(caps, capsStatus))
    const capsCalls = () => fetchStub.getCalls().filter((c) => /\/search\/entities\/capabilities$/.test(String(c.args[0])))

    beforeEach(() => {
      fetchStub = sinon.stub(globalThis, 'fetch')
      registered = {}
      sdkServer = { _instructions: 'Documents.' }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: {
          registerTool: (name: string, config: any, handler: any) => {
            registered[name] = { config, handler, remove: () => { delete registered[name] } }
            return registered[name]
          },
          _registeredTools: registered,
          connect: sinon.stub().resolves(),
          server: sdkServer,
        },
      })
      sdkTransportExports.StreamableHTTPServerTransport = class {
        async handleRequest() {}
      }
    })

    // A distinct user per test: capabilities are cached per caller.
    const serve = async (userId: string, body: unknown, user: Record<string, unknown> = {}, opts: { query?: Record<string, string>; res?: any } = {}) => {
      const req = createMockRequest({
        headers: { authorization: 'Bearer t' },
        user: { userId, orgId: 'org-1', ...user },
        body,
        query: opts.query ?? {},
      })
      const res = opts.res ?? createMockResponse()
      await handleMCPRequest(appConfig)(req, res as any, createMockNext())
      return res
    }
    const list = { jsonrpc: '2.0', id: 1, method: 'tools/list' }
    const entityNames = () => Object.keys(registered).filter((n) => n === 'pipeshub_entities' || n === 'pipeshub_find_records')

    it('mounts both tools, with every action, where the deployment serves everything', async () => {
      answer(ALL)
      await serve('et-all', list)
      expect(entityNames()).to.deep.equal(['pipeshub_entities', 'pipeshub_find_records'])
      expect(registered.pipeshub_find_records.config.inputSchema.shape.action.options).to.deep.equal(['by_person', 'by_value', 'by_entities'])
      expect(sdkServer._instructions).to.include('## People, entities and values').and.include('by_entities')
      expect(capsCalls()).to.have.length(1)
      expect(capsCalls()[0].args[1].headers.authorization).to.equal('Bearer t')
    })

    it('mounts only what the deployment serves', async () => {
      answer(NONE_BUT_PEOPLE)
      await serve('et-people', list)
      expect(entityNames()).to.deep.equal(['pipeshub_find_records'])
      expect(registered.pipeshub_find_records.config.inputSchema.shape.action.options).to.deep.equal(['by_person'])
      expect(sdkServer._instructions).to.not.include('by_value').and.not.include('pipeshub_entities')
    })

    it('leaves the entity section out whole, tools still mounted, when it would pass what a client keeps', async () => {
      // As long as @pipeshub-ai/mcp 5.0.0's text with chat and actions on: the section would end past 4,096 characters.
      const packageText = 'D'.repeat(3492)
      sdkServer._instructions = packageText
      answer(ALL)
      await serve('et-long', list)
      expect(entityNames()).to.deep.equal(['pipeshub_entities', 'pipeshub_find_records'])
      expect(sdkServer._instructions).to.equal(packageText)
    })

    it('lists both tools as temporarily unavailable, naming no action, when the capabilities cannot be asked', async () => {
      answer({ detail: 'down' }, 503)
      await serve('et-down', list)
      expect(entityNames()).to.deep.equal(['pipeshub_entities', 'pipeshub_find_records'])
      for (const name of entityNames()) {
        const { config, handler } = registered[name]
        expect(config.description, name).to.include('Temporarily unavailable').and.include('search service')
        expect(config.inputSchema, 'no action is guessed').to.equal(undefined)
        expect(config.annotations.readOnlyHint, name).to.equal(true)
        const result = await handler({})
        expect(result.isError).to.equal(true)
        expect(JSON.parse(result.content[0].text)).to.deep.equal({ error: entityTools.ENTITY_LOOKUP_UNAVAILABLE_MESSAGE })
      }
      expect(sdkServer._instructions).to.match(/^Documents\./).and.include("PipesHub's search service was unavailable")
      expect(sdkServer._instructions).to.not.include('action:')
    })

    it('does the same when the query service refuses the connection', async () => {
      fetchStub.callsFake(async (url: string) => {
        if (/\/code-graph\/repos$/.test(url)) return json({ repos: [] })
        throw Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNREFUSED' } })
      })
      await serve('et-refused', list)
      expect(capsCalls()).to.have.length(2)
      expect(entityNames()).to.deep.equal(['pipeshub_entities', 'pipeshub_find_records'])
      expect(registered.pipeshub_entities.config.description).to.include('Temporarily unavailable')
    })

    it('keeps a tool an admin turned off out of the outage notice', async () => {
      answer({ detail: 'down' }, 503)
      const res: any = { ...createMockResponse(), locals: { mcpAccessPolicy: { enabled: true, allowWriteTools: true, disabledTools: ['pipeshub_entities'] } } }
      res.status.returns(res)
      await serve('et-down-admin-off', list, {}, { res })
      expect(entityNames()).to.deep.equal(['pipeshub_find_records'])
      expect(sdkServer._instructions).to.include('pipeshub_find_records').and.not.include('pipeshub_entities')
    })

    it('mounts nothing, and adds no instructions, when the query service refuses the token', async () => {
      answer({ detail: 'scope' }, 403)
      await serve('et-refused-token', list)
      expect(entityNames()).to.deep.equal([])
      expect(sdkServer._instructions).to.equal('Documents.')
    })

    it('leaves them out for an OAuth token without a search scope, without asking', async () => {
      answer(ALL)
      await serve('et-no-scope', list, { isOAuth: true, oauthScopes: ['kb:read'] })
      expect(entityNames()).to.deep.equal([])
      expect(capsCalls()).to.have.length(0)
    })

    for (const scope of ['semantic:read', 'semantic:write']) {
      it(`mounts them for an OAuth token with ${scope}`, async () => {
        answer(ALL)
        await serve(`et-${scope}`, list, { isOAuth: true, oauthScopes: [scope] })
        expect(entityNames()).to.deep.equal(['pipeshub_entities', 'pipeshub_find_records'])
      })
    }

    it('mounts them for a call to one, and not for a request that cannot reach one', async () => {
      answer(ALL)
      await serve('et-call', { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'pipeshub_entities' } })
      expect(entityNames()).to.include('pipeshub_entities')
      fetchStub.resetHistory()
      registered = {}
      await serve('et-ping', { jsonrpc: '2.0', id: 3, method: 'ping' })
      expect(capsCalls()).to.have.length(0)
    })

    it('sends no entity tools for ?tools=code', async () => {
      answer(ALL)
      await serve('et-code-only', { jsonrpc: '2.0', id: 1, method: 'initialize', params: {} }, {}, { query: { tools: 'code' } })
      expect(entityNames()).to.deep.equal([])
      expect(capsCalls()).to.have.length(0)
    })

    it('leaves out a tool an admin turned off, and its instructions', async () => {
      answer(ALL)
      const res: any = { ...createMockResponse(), locals: { mcpAccessPolicy: { enabled: true, allowWriteTools: true, disabledTools: ['pipeshub_entities'] } } }
      res.status.returns(res)
      await serve('et-admin-off', list, {}, { res })
      expect(entityNames()).to.deep.equal(['pipeshub_find_records'])
      expect(sdkServer._instructions).to.not.include('pipeshub_entities')
    })

    it('does not ask when an admin turned both off', async () => {
      answer(ALL)
      const res: any = { ...createMockResponse(), locals: { mcpAccessPolicy: { enabled: true, allowWriteTools: true, disabledTools: ['pipeshub_entities', 'pipeshub_find_records'] } } }
      res.status.returns(res)
      await serve('et-admin-all-off', list, {}, { res })
      expect(entityNames()).to.deep.equal([])
      expect(capsCalls()).to.have.length(0)
    })

    it('asks a token without a search scope that calls one for semantic:read', async () => {
      const res: any = createMockResponse()
      res.set = sinon.stub().returns(res)
      await serve('et-step-up', { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'pipeshub_find_records' } },
        { isOAuth: true, oauthClientId: 'client-1', oauthScopes: ['kb:read'] }, { res })
      expect(res.status.calledWith(403)).to.equal(true)
      expect(res.set.firstCall.args[1]).to.contain('error="insufficient_scope"').and.contain('semantic:read')
      expect(capsCalls()).to.have.length(0)
    })
  })

  describe('scopes, step-up and the audit trail', () => {
    const oauthReq = (scopes: string[], body: unknown = {}) =>
      createMockRequest({
        headers: { authorization: 'Bearer t' },
        body,
        user: { userId: 'u1', orgId: 'o1', isOAuth: true, oauthClientId: 'client-1', oauthScopes: scopes },
      })
    let origRequired: any
    let createOpts: any

    beforeEach(() => {
      origRequired = oauthScopesExports.requiredOAuthScopes
      oauthScopesExports.requiredOAuthScopes = (tool: string) =>
        ({ pipeshub_upload: ['kb:upload'] } as Record<string, string[]>)[tool]
      createOpts = undefined
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        createOpts = opts
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })
    })

    afterEach(() => {
      oauthScopesExports.requiredOAuthScopes = origRequired
    })

    it('answers a call to a tool the token lacks scopes for with an insufficient_scope 403', async () => {
      const res = createMockResponse() as any
      res.set = sinon.stub().returns(res)
      const body = { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'pipeshub_upload' } }

      await handleMCPRequest(appConfig)(oauthReq(['kb:read'], body), res, createMockNext())

      expect(res.status.calledWith(403)).to.be.true
      const [header, challenge] = res.set.firstCall.args
      expect(header).to.equal('WWW-Authenticate')
      expect(challenge).to.contain('error="insufficient_scope"').and.contain('scope="kb:read kb:upload"')
      expect(createOpts, 'no server is built').to.be.undefined
    })

    it('asks a token that can read agents but not chat for conversation:chat when it calls pipeshub_agents', async () => {
      const res = createMockResponse() as any
      res.set = sinon.stub().returns(res)
      const body = { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'pipeshub_agents' } }
      // The package's own table names agent:read alone for this tool.
      oauthScopesExports.requiredOAuthScopes = (tool: string) =>
        ({ pipeshub_agents: ['agent:read'] } as Record<string, string[]>)[tool]

      await handleMCPRequest(appConfig)(oauthReq(['kb:read', 'agent:read'], body), res, createMockNext())

      expect(res.status.calledWith(403)).to.be.true
      const [header, challenge] = res.set.firstCall.args
      expect(header).to.equal('WWW-Authenticate')
      expect(challenge).to.contain('error="insufficient_scope"').and.contain('scope="kb:read agent:read conversation:chat"')
      expect(createOpts, 'no server is built').to.be.undefined
    })

    it('lets a token with agent:read and conversation:chat call pipeshub_agents', async () => {
      const res = createMockResponse() as any
      res.set = sinon.stub().returns(res)
      const body = { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'pipeshub_agents' } }
      oauthScopesExports.requiredOAuthScopes = (tool: string) =>
        ({ pipeshub_agents: ['agent:read'] } as Record<string, string[]>)[tool]

      await handleMCPRequest(appConfig)(oauthReq(['agent:read', 'conversation:chat'], body), res, createMockNext())

      expect(res.status.calledWith(403)).to.be.false
      expect(createOpts).to.not.be.undefined
    })

    it('marks that refusal as a missing scope in the agent activity log', async () => {
      const marked = sinon.spy(agentCallRecorder, 'markScopeDenied')
      const res = createMockResponse() as any
      res.set = sinon.stub().returns(res)
      const req = oauthReq(['kb:read'], { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'pipeshub_upload' } })

      await handleMCPRequest(appConfig)(req, res, createMockNext())

      expect(marked.calledOnceWithExactly(req)).to.equal(true)
    })

    it("lists tools by the token's scopes, and lets chat act only with agent:execute", async () => {
      await handleMCPRequest(appConfig)(oauthReq(['conversation:chat']), createMockResponse() as any, createMockNext())
      expect(createOpts.grantedOAuthScopes).to.deep.equal(['conversation:chat'])
      expect(createOpts.allowChatActions).to.be.false

      await handleMCPRequest(appConfig)(oauthReq(['conversation:chat', 'agent:execute']), createMockResponse() as any, createMockNext())
      expect(createOpts.allowChatActions).to.be.true
    })

    it('always offers the citations card: the stateless server cannot see the client\'s initialize', async () => {
      await handleMCPRequest(appConfig)(oauthReq(['kb:read']), createMockResponse() as any, createMockNext())
      expect(createOpts.apps).to.equal(true)
    })

    it('records each tool call with who, which app and which tool, never the arguments', async () => {
      const info = sinon.stub(Logger.prototype, 'info')
      await handleMCPRequest(appConfig)(oauthReq(['kb:read']), createMockResponse() as any, createMockNext())

      // The tool runs inside the request, where authentication bound the caller's org.
      runWithOrgContext(makeOrgContext({ orgId: 'o1', userId: 'u1', kind: 'user', source: 'jwt' }), () =>
        createOpts.onToolCall({ tool: 'pipeshub_search', durationMs: 12, isError: false, argumentNames: ['query'] }),
      )

      const entry = info.getCalls().find((c) => c.args[0] === 'mcp.tool_call.end')
      expect(entry, 'tool call line').to.exist
      expect(entry!.args[1]).to.include({
        org_id: 'o1', user_id: 'u1', client_id: 'client-1',
        tool: 'pipeshub_search', duration_ms: 12, outcome: 'success',
      })
      expect(entry!.args[1].argument_names).to.deep.equal(['query'])
      expect(entry!.args[1]).to.not.have.property('audit')
    })
  })

  describe('loopback calls and disconnects', () => {
    it("marks the tools' API calls with a relay header bound to the caller's token", async () => {
      let capturedOpts: any
      mcpCoreExports.PipeshubCore = function (opts: any) { capturedOpts = opts }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves() } }
      })
      const req = createMockRequest({ headers: { authorization: 'Bearer tok-1' }, body: {} })

      await handleMCPRequest(appConfig)(req, createMockResponse() as any, createMockNext())

      const outgoing = new Request('http://localhost:3000/api/v1/search', {
        headers: { authorization: 'Bearer tok-1' },
      })
      for (const hook of capturedOpts.httpClient.hooks) hook(outgoing)
      const relayed = {
        headers: {
          authorization: 'Bearer tok-1',
          [MCP_RELAY_HEADER]: outgoing.headers.get(MCP_RELAY_HEADER) ?? undefined,
        },
      }
      const key = relayKey(appConfig.scopedJwtSecret)
      expect(isMcpRelay(relayed as any, key)).to.be.true
      expect(isMcpRelay({ headers: { ...relayed.headers, authorization: 'Bearer other' } } as any, key)).to.be.false
    })

    it("sends the tools' API calls under this request's id, still classified as MCP", async () => {
      let capturedOpts: any
      mcpCoreExports.PipeshubCore = function (opts: any) { capturedOpts = opts }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves() } }
      })
      const req = createMockRequest({ headers: { authorization: 'Bearer tok-1' }, body: {} })

      await runWithRequestContext({ rootId: 'web-outer', client: { channel: 'api' } }, () =>
        handleMCPRequest(appConfig)(req, createMockResponse() as any, createMockNext()),
      )

      const outgoing = new Request('http://localhost:3000/api/v1/search', {
        headers: { authorization: 'Bearer tok-1', 'x-request-id': 'mcp-u1-fresh' },
      })
      await runWithRequestContext({ rootId: 'web-outer', client: { channel: 'api' } }, async () => {
        for (const hook of capturedOpts.httpClient.hooks) hook(outgoing)
      })
      expect(outgoing.headers.get('x-request-id')).to.equal('web-outer')
      const headers = Object.fromEntries(outgoing.headers.entries())
      expect(classifyCaller(headers).channel).to.equal('mcp')
    })

    it('logs a browser-sent /mcp request, and its tool calls, as channel mcp', async () => {
      let capturedOpts: any
      mcpCoreExports.PipeshubCore = function (opts: any) { capturedOpts = opts }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves() } }
      })
      const req = createMockRequest({ headers: { authorization: 'Bearer tok-1' }, body: {} })
      const outgoing = new Request('http://localhost:3000/api/v1/search', {
        headers: { authorization: 'Bearer tok-1' },
      })

      await runWithRequestContext({ rootId: 'web-outer', client: { channel: 'web' } }, async () => {
        await handleMCPRequest(appConfig)(req, createMockResponse() as any, createMockNext())
        expect(currentChannel()).to.equal('mcp')
        for (const hook of capturedOpts.httpClient.hooks) hook(outgoing)
      })
      expect(outgoing.headers.get(HEADER_CHANNEL)).to.equal('mcp')
    })

    it('closes the server when the client hangs up, which aborts the running tool call', async () => {
      const close = sinon.stub().resolves()
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), close },
      })
      const res = createMockResponse()

      await handleMCPRequest(appConfig)(createMockRequest({ headers: {}, body: {} }), res as any, createMockNext())

      const onClose = res.on.getCalls().find((c: any) => c.args[0] === 'close')
      expect(onClose, 'close listener').to.exist
      onClose!.args[1]()
      expect(close.calledOnce).to.be.true
    })
  })

  describe('token extraction', () => {
    it('should extract Bearer token from Authorization header', async () => {
      let capturedOpts: any
      mcpCoreExports.PipeshubCore = class {
        constructor(opts: any) { capturedOpts = opts }
      }
      const connectStub = sinon.stub().resolves()
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: connectStub } }
      })

      const req = createMockRequest({
        headers: { authorization: 'Bearer my-secret-token-123' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(capturedOpts.security.bearerAuth).to.equal('my-secret-token-123')
    })

    it('should use empty string when Authorization header is missing', async () => {
      let capturedOpts: any
      mcpCoreExports.PipeshubCore = class {
        constructor(opts: any) { capturedOpts = opts }
      }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(capturedOpts.security.bearerAuth).to.equal('')
    })

    it('should handle Authorization header without Bearer prefix', async () => {
      let capturedOpts: any
      mcpCoreExports.PipeshubCore = class {
        constructor(opts: any) { capturedOpts = opts }
      }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })

      const req = createMockRequest({
        headers: { authorization: 'Basic abc123' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      // 'Basic abc123'.replace('Bearer ', '') === 'Basic abc123' (no match)
      expect(capturedOpts.security.bearerAuth).to.equal('Basic abc123')
    })

    it('should handle Authorization header that is exactly "Bearer "', async () => {
      let capturedOpts: any
      mcpCoreExports.PipeshubCore = class {
        constructor(opts: any) { capturedOpts = opts }
      }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })

      const req = createMockRequest({
        headers: { authorization: 'Bearer ' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(capturedOpts.security.bearerAuth).to.equal('')
    })
  })

  // =========================================================================
  // serverURL construction
  // =========================================================================
  describe('serverURL construction', () => {
    it('should construct serverURL from appConfig.oauthBackendUrl + /api/v1', async () => {
      let capturedServerURL: string | undefined
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        capturedServerURL = opts.serverURL
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })

      appConfig.oauthBackendUrl = 'https://my-backend.example.com'
      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(capturedServerURL).to.equal('https://my-backend.example.com/api/v1')
    })

    it('should pass same serverURL to PipeshubCore', async () => {
      let coreServerURL: string | undefined
      mcpCoreExports.PipeshubCore = class {
        constructor(opts: any) { coreServerURL = opts.serverURL }
      }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        // Invoke getSDK to trigger PipeshubCore instantiation
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })

      appConfig.oauthBackendUrl = 'http://localhost:3001'
      appConfig.frontendUrl = 'http://localhost:3001'
      const req = createMockRequest({ headers: { authorization: 'Bearer t' }, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(coreServerURL).to.equal('http://localhost:3001/api/v1')
    })
  })

  describe('links the tools hand to the user', () => {
    // The package builds a link on its API client's origin (webOrigin in
    // tools/_writeHelpers.js), so that origin is what the user opens.
    let coreOpts: any
    beforeEach(() => {
      coreOpts = undefined
      mcpCoreExports.PipeshubCore = function PipeshubCore(opts: any) {
        coreOpts = opts
      }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })
    })

    const run = async () => {
      const req = createMockRequest({ headers: { authorization: 'Bearer tok-1' }, body: {} })
      await handleMCPRequest(appConfig)(req, createMockResponse() as any, createMockNext())
    }
    const send = (request: Request): Request =>
      coreOpts.httpClient.hooks.reduce((r: Request, hook: any) => hook(r) ?? r, request)

    it('builds them on the public dashboard URL, not the loopback API', async () => {
      appConfig.oauthBackendUrl = 'http://localhost:3000'
      appConfig.frontendUrl = 'https://pipeshub.example.com'

      await run()

      expect(new URL(coreOpts.serverURL).origin).to.equal('https://pipeshub.example.com')
      const link = new URL('/workspace/connectors/personal/', new URL(coreOpts.serverURL).origin)
      expect(link.toString()).to.equal('https://pipeshub.example.com/workspace/connectors/personal/')
    })

    it('still sends the API calls to loopback, with the relay header and body', async () => {
      appConfig.oauthBackendUrl = 'http://localhost:3000'
      appConfig.frontendUrl = 'https://pipeshub.example.com/'

      await run()

      const sent = send(new Request(`${coreOpts.serverURL}/search?q=1`, {
        method: 'POST',
        headers: { authorization: 'Bearer tok-1', 'content-type': 'application/json' },
        body: JSON.stringify({ query: 'q' }),
      }))
      expect(sent.url).to.equal('http://localhost:3000/api/v1/search?q=1')
      expect(sent.method).to.equal('POST')
      expect(sent.headers.get(MCP_RELAY_HEADER)).to.be.a('string')
      expect(await sent.json()).to.deep.equal({ query: 'q' })
    })

    it('leaves the client alone when the dashboard is served from the API origin', async () => {
      appConfig.oauthBackendUrl = 'http://localhost:3000'
      appConfig.frontendUrl = 'http://localhost:3000'

      await run()

      expect(coreOpts.serverURL).to.equal('http://localhost:3000/api/v1')
      const request = new Request('http://localhost:3000/api/v1/search')
      expect(send(request)).to.equal(request)
    })
  })

  // =========================================================================
  // StreamableHTTPServerTransport instantiation
  // =========================================================================
  describe('StreamableHTTPServerTransport', () => {
    it('should create transport with sessionIdGenerator: undefined', async () => {
      let capturedTransportOpts: any
      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor(opts: any) { capturedTransportOpts = opts }
        handleRequest() { return Promise.resolve() }
      }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(capturedTransportOpts).to.have.property('sessionIdGenerator', undefined)
    })

    it('should pass transport instance to mcpServer.connect', async () => {
      let transportInstance: any
      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor() { transportInstance = this }
        handleRequest() { return Promise.resolve() }
      }
      const connectStub = sinon.stub().resolves()
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: connectStub },
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(connectStub.calledOnce).to.be.true
      expect(connectStub.firstCall.args[0]).to.equal(transportInstance)
    })

    it('should call transport.handleRequest with req, res, req.body', async () => {
      const handleRequestStub = sinon.stub().resolves()
      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor() {}
        handleRequest = handleRequestStub
      }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })

      const body = { jsonrpc: '2.0', method: 'initialize', id: 1 }
      const req = createMockRequest({ headers: {}, body })
      const res = createMockResponse()
      const next = createMockNext()

      // initialize asks the query service whether the caller has code repos.
      sinon.stub(globalThis, 'fetch').resolves(new Response(JSON.stringify({ repos: [] }), {
        status: 200, headers: { 'content-type': 'application/json' },
      }))
      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(handleRequestStub.calledOnce).to.be.true
      expect(handleRequestStub.firstCall.args[0]).to.equal(req)
      expect(handleRequestStub.firstCall.args[1]).to.equal(res)
      expect(handleRequestStub.firstCall.args[2]).to.equal(body)
    })
  })

  // =========================================================================
  // createMCPServer arguments
  // =========================================================================
  describe('createMCPServer configuration', () => {
    // Which tools a token is shown is decided by the scopes it holds (grantedOAuthScopes), so the
    // controller mounts every group for a token and no longer guesses from the kb scopes.
    describe('tool scopes', () => {
      const optionsFor = async (user: Record<string, unknown> | undefined) => {
        const createStub = sinon.stub().returns({
          server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
        })
        mcpServerExports.createMCPServer = createStub
        await handleMCPRequest(appConfig)(
          createMockRequest({ headers: {}, body: {}, ...(user ? { user } : {}) }),
          createMockResponse() as any,
          createMockNext(),
        )
        return createStub.firstCall.args[0]
      }

      it('mounts every group for a token with connector:write and connector:sync but no kb scopes', async () => {
        const opts = await optionsFor({
          userId: 'u', orgId: 'o', isOAuth: true,
          oauthScopes: ['kb:read', 'connector:write', 'connector:sync'],
        })
        expect(opts.scopes).to.equal(undefined)
        expect(opts.grantedOAuthScopes).to.deep.equal(['kb:read', 'connector:write', 'connector:sync'])
      })

      it('leaves the choice of tools to the scopes the token holds', async () => {
        const opts = await optionsFor({ userId: 'u', orgId: 'o', isOAuth: true, oauthScopes: ['kb:read'] })
        expect(opts.scopes).to.equal(undefined)
        expect(opts.grantedOAuthScopes).to.deep.equal(['kb:read'])
      })

      it('mounts every tool for a session user, as requireScopes lets them through', async () => {
        const opts = await optionsFor({ userId: 'u', orgId: 'o' })
        expect(opts.scopes).to.equal(undefined)
        expect(opts.grantedOAuthScopes).to.equal(undefined)
      })

      it('mounts the read tools only when the admin policy turns the write tools off', async () => {
        const createStub = sinon.stub().returns({
          server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
        })
        mcpServerExports.createMCPServer = createStub
        const res: any = { ...createMockResponse(), locals: { mcpAccessPolicy: { enabled: true, allowWriteTools: false, disabledTools: [] } } }
        res.status.returns(res)
        await handleMCPRequest(appConfig)(
          createMockRequest({ headers: {}, body: {}, user: { userId: 'u', orgId: 'o', isOAuth: true, oauthScopes: ['connector:write', 'connector:sync'] } }),
          res,
          createMockNext(),
        )
        expect(createStub.firstCall.args[0].scopes).to.deep.equal(['read'])
      })
    })

    it('should call createMCPServer with dynamic: false', async () => {
      const createStub = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })
      mcpServerExports.createMCPServer = createStub

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(createStub.calledOnce).to.be.true
      expect(createStub.firstCall.args[0].dynamic).to.be.false
    })

    it('should call createMCPServer with correct serverURL', async () => {
      const createStub = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })
      mcpServerExports.createMCPServer = createStub
      appConfig.oauthBackendUrl = 'https://prod.example.com'

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(createStub.firstCall.args[0].serverURL).to.equal('https://prod.example.com/api/v1')
    })

    it('should pass logger with level, info, debug, warning, error functions', async () => {
      const createStub = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })
      mcpServerExports.createMCPServer = createStub

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      const loggerArg = createStub.firstCall.args[0].logger
      expect(loggerArg).to.have.property('level')
      expect(loggerArg.info).to.be.a('function')
      expect(loggerArg.debug).to.be.a('function')
      expect(loggerArg.warning).to.be.a('function')
      expect(loggerArg.error).to.be.a('function')
    })

    it('should pass getSDK factory that creates PipeshubCore', async () => {
      let sdkInstance: any
      mcpCoreExports.PipeshubCore = class {
        constructor(opts: any) { sdkInstance = { opts, instance: this } }
      }
      const createStub = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })
      mcpServerExports.createMCPServer = createStub

      const req = createMockRequest({
        headers: { authorization: 'Bearer test-tok' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(sdkInstance).to.exist
      expect(sdkInstance.opts.security.bearerAuth).to.equal('test-tok')
    })

    it('should provide getSDK factory that always creates a new PipeshubCore instance', async () => {
      const instances: any[] = []
      mcpCoreExports.PipeshubCore = class {
        constructor() { instances.push(this) }
      }
      const createStub = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })
      mcpServerExports.createMCPServer = createStub

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(instances).to.have.length(2)
      expect(instances[0]).to.not.equal(instances[1])
    })
  })

  // =========================================================================
  // Successful flow
  // =========================================================================
  describe('successful request flow', () => {
    it('should not call next on success', async () => {
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.called).to.be.false
    })

    it('should complete the full flow: import → transport → server → connect → handleRequest', async () => {
      const callOrder: string[] = []

      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor() { callOrder.push('transport-created') }
        handleRequest() {
          callOrder.push('handle-request')
          return Promise.resolve()
        }
      }
      const connectStub = sinon.stub().callsFake(() => {
        callOrder.push('server-connected')
        return Promise.resolve()
      })
      mcpServerExports.createMCPServer = sinon.stub().callsFake(() => {
        callOrder.push('server-created')
        return { server: { registerTool: () => undefined, connect: connectStub } }
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(callOrder).to.deep.equal([
        'transport-created',
        'server-created',
        'server-connected',
        'handle-request',
      ])
    })

    it('should work with POST request', async () => {
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({
        method: 'POST',
        headers: { authorization: 'Bearer tok' },
        body: { jsonrpc: '2.0', method: 'tools/list', id: 1 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.called).to.be.false
    })

    it('should work with GET request', async () => {
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({
        method: 'GET',
        headers: { authorization: 'Bearer tok' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.called).to.be.false
    })
  })

  // =========================================================================
  // Request-ID and completion logging
  // =========================================================================
  describe('request-ID logging', () => {
    let infoStub: sinon.SinonStub
    let errorStub: sinon.SinonStub
    let debugStub: sinon.SinonStub
    let handle: typeof handleMCPRequest

    // The controller takes its logger once, at load, and under mocha's parallel
    // workers another file may have loaded it with a logger that stubs on
    // Logger.prototype never reach: load a private copy that logs to a recorder.
    beforeEach(() => {
      infoStub = sinon.stub()
      errorStub = sinon.stub()
      debugStub = sinon.stub()
      const recorder = { info: infoStub, error: errorStub, warn: sinon.stub(), debug: debugStub } as unknown as Logger
      const modulePath = require.resolve('../../../../src/modules/mcp/controller/mcp.controller')
      const original = require.cache[modulePath]
      delete require.cache[modulePath]
      const getInstance = sinon.stub(Logger, 'getInstance').returns(recorder)
      try {
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        handle = (require(modulePath) as { handleMCPRequest: typeof handleMCPRequest }).handleMCPRequest
      } finally {
        getInstance.restore()
        if (original) require.cache[modulePath] = original
        else delete require.cache[modulePath]
      }
    })

    it('should log success with requestId and JSON-RPC method when x-request-id header is provided', async () => {
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({
        headers: { 'x-request-id': 'pilot-1' },
        context: { requestId: 'pilot-1' },
        body: { jsonrpc: '2.0', method: 'initialize', id: 1 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      // initialize asks the query service whether the caller has code repos.
      sinon.stub(globalThis, 'fetch').resolves(new Response(JSON.stringify({ repos: [] }), {
        status: 200, headers: { 'content-type': 'application/json' },
      }))
      await handle(appConfig)(req, res as any, next)

      // the access line is the request's INFO line; this one adds the JSON-RPC method, at DEBUG
      expect(infoStub.called).to.be.false
      expect(debugStub.calledOnce).to.be.true
      expect(debugStub.firstCall.args[0]).to.equal('MCP request completed')
      expect(debugStub.firstCall.args[1]).to.deep.equal({
        jsonrpc_method: 'initialize',
      })
      expect(next.called).to.be.false
    })

    it('should log success with requestId when parsed via requestContextMiddleware', async () => {
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { connect: sinon.stub().resolves(), server: {} },
      })

      const getStub = sinon.stub()
      getStub.withArgs('user-agent').returns('test-agent')
      getStub.withArgs('X-Request-ID').returns('pilot-1')

      const req = createMockRequest({
        headers: { 'x-request-id': 'pilot-1' },
        get: getStub,
        body: { jsonrpc: '2.0', method: 'tools/call', id: 2 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      requestContextMiddleware(req, res as any, () => {})
      await handle(appConfig)(req, res as any, next)

      // the access line is the request's INFO line; this one adds the JSON-RPC method, at DEBUG
      expect(infoStub.called).to.be.false
      expect(debugStub.calledOnce).to.be.true
      expect(debugStub.firstCall.args[0]).to.equal('MCP request completed')
      expect(debugStub.firstCall.args[1]).to.deep.equal({
        jsonrpc_method: 'tools/call',
      })
      expect(next.called).to.be.false
    })

    it('should log success with requestId undefined when context is missing', async () => {
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({
        body: { jsonrpc: '2.0', method: 'tools/list', id: 3 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      // tools/list asks the query service whether the caller has code repos.
      const fetchStub = sinon.stub(globalThis, 'fetch').resolves(
        new Response(JSON.stringify({ repos: [] }), {
          status: 200, headers: { 'content-type': 'application/json' },
        }),
      )
      try {
        await handle(appConfig)(req, res as any, next)
      } finally {
        fetchStub.restore()
      }

      // the access line is the request's INFO line; this one adds the JSON-RPC method, at DEBUG
      expect(infoStub.called).to.be.false
      expect(debugStub.calledOnce).to.be.true
      expect(debugStub.firstCall.args[0]).to.equal('MCP request completed')
      expect(debugStub.firstCall.args[1]).to.deep.equal({
        jsonrpc_method: 'tools/list',
      })
      expect(next.called).to.be.false
    })

    it('passes a transport failure to the error middleware without logging it', async () => {
      const error = new Error('transport failure')
      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor() {}
        handleRequest() {
          return Promise.reject(error)
        }
      }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({
        method: 'POST',
        headers: { 'x-request-id': 'pilot-1' },
        context: { requestId: 'pilot-1' },
        user: { userId: 'user-42' },
        body: { jsonrpc: '2.0', method: 'tools/call', id: 4 },
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handle(appConfig)(req, res as any, next)

      // the error middleware logs it once
      expect(errorStub.called).to.be.false
      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.equal(error)
    })

    it('passes a set-up failure to the error middleware without logging it', async () => {
      const error = new Error('init failure')
      mcpServerExports.createMCPServer = sinon.stub().throws(error)

      const req = createMockRequest({
        method: 'POST',
        user: { userId: 'user-42' },
        body: {},
      })
      const res = createMockResponse()
      const next = createMockNext()

      await handle(appConfig)(req, res as any, next)

      expect(errorStub.called).to.be.false
      expect(next.calledOnce).to.be.true
    })
  })

  // =========================================================================
  // Error handling — negative tests
  // =========================================================================
  describe('error handling', () => {
    let errorStub: sinon.SinonStub

    beforeEach(() => {
      if (typeof (Logger.prototype.error as any).restore === 'function') {
        (Logger.prototype.error as any).restore()
      }
      errorStub = sinon.stub(Logger.prototype, 'error')
    })

    afterEach(() => {
      if (typeof (Logger.prototype.error as any).restore === 'function') {
        (Logger.prototype.error as any).restore()
      }
    })

    it('should call next(error) when createMCPServer throws', async () => {
      const error = new Error('createMCPServer failed')
      mcpServerExports.createMCPServer = sinon.stub().throws(error)

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.equal(error)
    })

    it('should call next(error) when mcpServer.connect rejects', async () => {
      const error = new Error('connect failed')
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().rejects(error) },
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.equal(error)
    })

    it('should call next(error) when transport.handleRequest rejects', async () => {
      const error = new Error('handleRequest failed')
      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor() {}
        handleRequest() { return Promise.reject(error) }
      }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.equal(error)
    })

    it('should call next(error) when StreamableHTTPServerTransport constructor throws', async () => {
      const error = new Error('transport constructor failed')
      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor() { throw error }
      }

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.equal(error)
    })

    it('should call next(error) when PipeshubCore constructor throws inside getSDK', async () => {
      const error = new Error('PipeshubCore init failed')
      mcpCoreExports.PipeshubCore = class {
        constructor() { throw error }
      }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK() // This triggers PipeshubCore constructor → throws
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })

      const req = createMockRequest({ headers: {}, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handleMCPRequest(appConfig)(req, res as any, next)

      expect(next.calledOnce).to.be.true
      expect(next.firstCall.args[0]).to.equal(error)
    })

    // it('should log error with error.message, req.method, and req.user.userId', async () => {
    //   const error = new Error('test error message')
    //   mcpServerExports.createMCPServer = sinon.stub().throws(error)
    //
    //   const req = createAuthenticatedRequest('user-42', 'org-1', 'user@test.com', {
    //     method: 'POST',
    //     headers: { authorization: 'Bearer tok' },
    //     body: {},
    //   })
    //   const res = createMockResponse()
    //   const next = createMockNext()
    //
    //   await handleMCPRequest(appConfig)(req, res as any, next)
    //
    //   expect(errorStub.calledOnce).to.be.true
    //   expect(errorStub.firstCall.args[0]).to.equal('MCP request failed')
    //   expect(errorStub.firstCall.args[1]).to.deep.include({
    //     error: 'test error message',
    //     method: 'POST',
    //     userId: 'user-42',
    //   })
    // })
    //
    // it('should log userId as undefined when req.user is not set', async () => {
    //   const error = new Error('no-user error')
    //   mcpServerExports.createMCPServer = sinon.stub().throws(error)
    //
    //   const req = createMockRequest({
    //     method: 'GET',
    //     headers: {},
    //     body: {},
    //     user: undefined,
    //   })
    //   const res = createMockResponse()
    //   const next = createMockNext()
    //
    //   await handleMCPRequest(appConfig)(req, res as any, next)
    //
    //   expect(errorStub.calledOnce).to.be.true
    //   expect(errorStub.firstCall.args[1].userId).to.be.undefined
    // })
    //
    // it('should log userId as undefined when req.user exists but has no userId', async () => {
    //   const error = new Error('partial user')
    //   mcpServerExports.createMCPServer = sinon.stub().throws(error)
    //
    //   const req = createMockRequest({
    //     method: 'POST',
    //     headers: {},
    //     body: {},
    //     user: { email: 'x@y.com' },
    //   })
    //   const res = createMockResponse()
    //   const next = createMockNext()
    //
    //   await handleMCPRequest(appConfig)(req, res as any, next)
    //
    //   expect(errorStub.firstCall.args[1].userId).to.be.undefined
    // })
    //
    // it('should log the request method in error metadata', async () => {
    //   const error = new Error('method test')
    //   mcpServerExports.createMCPServer = sinon.stub().throws(error)
    //
    //   const req = createMockRequest({ method: 'DELETE', headers: {}, body: {} })
    //   const res = createMockResponse()
    //   const next = createMockNext()
    //
    //   await handleMCPRequest(appConfig)(req, res as any, next)
    //
    //   expect(errorStub.firstCall.args[1].method).to.equal('DELETE')
    // })
  })

  // =========================================================================
  // Multiple sequential requests
  // =========================================================================
  describe('multiple requests', () => {
    it('should handle multiple sequential requests independently', async () => {
      const tokens: string[] = []
      mcpCoreExports.PipeshubCore = class {
        constructor(opts: any) { tokens.push(opts.security.bearerAuth) }
      }
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        opts.getSDK()
        return { server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} } }
      })

      const handler = handleMCPRequest(appConfig)

      const req1 = createMockRequest({ headers: { authorization: 'Bearer token-a' }, body: {} })
      const req2 = createMockRequest({ headers: { authorization: 'Bearer token-b' }, body: {} })
      const res = createMockResponse()
      const next = createMockNext()

      await handler(req1, res as any, next)
      await handler(req2, res as any, next)

      expect(tokens).to.deep.equal(['token-a', 'token-b'])
    })

    it('should create a new transport for each request', async () => {
      const transports: any[] = []
      sdkTransportExports.StreamableHTTPServerTransport = class {
        constructor() { transports.push(this) }
        handleRequest() { return Promise.resolve() }
      }
      mcpServerExports.createMCPServer = sinon.stub().returns({
        server: { registerTool: () => undefined, connect: sinon.stub().resolves(), server: {} },
      })

      const handler = handleMCPRequest(appConfig)
      const res = createMockResponse()
      const next = createMockNext()

      await handler(createMockRequest({ headers: {}, body: {} }), res as any, next)
      await handler(createMockRequest({ headers: {}, body: {} }), res as any, next)

      expect(transports).to.have.length(2)
      expect(transports[0]).to.not.equal(transports[1])
    })
  })

  // =========================================================================
  // What the org's admins allow
  // =========================================================================
  describe('org MCP access settings', () => {
    const policyRes = (policy?: Record<string, unknown>) => {
      const res: any = { ...createMockResponse(), locals: policy ? { mcpAccessPolicy: { enabled: true, allowWriteTools: true, disabledTools: [], ...policy } } : {} }
      res.status.returns(res)
      res.set = sinon.stub().returns(res)
      return res
    }
    const sessionUser = { userId: 'u1', orgId: 'o1' }
    const call = (name: string) => ({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name } })
    let createOpts: any
    let removed: string[]
    let origRequired: any

    beforeEach(() => {
      createOpts = undefined
      removed = []
      origRequired = oauthScopesExports.requiredOAuthScopes
      oauthScopesExports.requiredOAuthScopes = (tool: string) =>
        ({ pipeshub_upload: ['kb:upload'], pipeshub_search: ['semantic:write'] } as Record<string, string[]>)[tool]
      mcpServerExports.createMCPServer = sinon.stub().callsFake((opts: any) => {
        createOpts = opts
        const tool = (name: string) => ({ remove: () => { removed.push(name) } })
        return {
          server: {
            _registeredTools: { pipeshub_search: tool('pipeshub_search'), pipeshub_sources: tool('pipeshub_sources') },
            registerTool: () => undefined,
            connect: sinon.stub().resolves(),
            server: {},
          },
        }
      })
      sinon.stub(McpToolCatalog, 'isWriteTool').resolves((name: string) => name === 'pipeshub_upload')
    })

    afterEach(() => {
      oauthScopesExports.requiredOAuthScopes = origRequired
    })

    it('serves no tool the server extension point adds, while a tool it changes stays', async () => {
      const edition = require('../../../../src/edition')
      const stub = sinon.stub(edition, 'extendMcpServer').callsFake(async (server: any) => {
        server._registeredTools.pipeshub_search.changed = true
        server._registeredTools.added_tool = { remove: () => { removed.push('added_tool') } }
      })
      try {
        await handleMCPRequest(appConfig)(
          createMockRequest({ user: sessionUser, body: { jsonrpc: '2.0', id: 1, method: 'tools/list' } }),
          policyRes(),
          createMockNext(),
        )
        expect(stub.calledOnce).to.equal(true)
        expect(removed).to.deep.equal(['added_tool'])
      } finally {
        stub.restore()
      }
    })

    it('changes nothing with the defaults: same scopes, chat actions, no chat override, no tool removed', async () => {
      await handleMCPRequest(appConfig)(createMockRequest({ user: sessionUser, body: call('pipeshub_upload') }), policyRes(), createMockNext())
      expect(createOpts.scopes).to.equal(undefined)
      expect(createOpts.allowChatActions).to.equal(true)
      expect(createOpts).to.not.have.property('chat')
      expect(removed).to.deep.equal([])
      expect((McpToolCatalog.isWriteTool as sinon.SinonStub).called, 'the catalog is not needed').to.equal(false)
    })

    it('mounts only the read tools and runs no chat actions while write tools are off', async () => {
      await handleMCPRequest(appConfig)(
        createMockRequest({ user: sessionUser, body: { jsonrpc: '2.0', id: 1, method: 'tools/list' } }),
        policyRes({ allowWriteTools: false }),
        createMockNext(),
      )
      expect(createOpts.scopes).to.deep.equal(['read'])
      expect(createOpts.allowChatActions).to.equal(false)
    })

    it('refuses a call to a write tool while write tools are off, before any step-up', async () => {
      const res = policyRes({ allowWriteTools: false })
      const req = createMockRequest({
        headers: { authorization: 'Bearer t' },
        user: { ...sessionUser, isOAuth: true, oauthScopes: ['kb:read'] },
        body: call('pipeshub_upload'),
      })
      await handleMCPRequest(appConfig)(req, res, createMockNext())
      expect(res.status.calledWith(403)).to.equal(true)
      expect(res.json.firstCall.args[0].error.message).to.equal('The pipeshub_upload tool is turned off for this organization by an admin.')
      expect(res.set.called, 'no insufficient_scope challenge').to.equal(false)
      expect(createOpts, 'no server is built').to.equal(undefined)
    })

    it('leaves a turned-off tool out of the listing and refuses calls to it, before any step-up', async () => {
      await handleMCPRequest(appConfig)(
        createMockRequest({ user: sessionUser, body: { jsonrpc: '2.0', id: 1, method: 'tools/list' } }),
        policyRes({ disabledTools: ['pipeshub_search'] }),
        createMockNext(),
      )
      expect(removed).to.deep.equal(['pipeshub_search'])

      createOpts = undefined
      const res = policyRes({ disabledTools: ['pipeshub_search'] })
      await handleMCPRequest(appConfig)(
        createMockRequest({ headers: { authorization: 'Bearer t' }, user: { ...sessionUser, isOAuth: true, oauthScopes: [] }, body: call('pipeshub_search') }),
        res,
        createMockNext(),
      )
      expect(res.status.calledWith(403)).to.equal(true)
      expect(res.json.firstCall.args[0].error.message).to.contain('pipeshub_search tool is turned off')
      expect(res.set.called).to.equal(false)
      expect(createOpts).to.equal(undefined)
    })

    it("hides this app's write tools while write tools are off, and keeps its read tools", async () => {
      const tools: Record<string, any> = {}
      mcpServerExports.createMCPServer = sinon.stub().callsFake(() => ({
        server: {
          _registeredTools: tools,
          registerTool: (name: string, config: any) => {
            tools[name] = { ...config, remove: () => { removed.push(name); delete tools[name] } }
          },
          connect: sinon.stub().resolves(),
          server: {},
        },
      }))
      sinon.stub(entityTools, 'callerEntityCapabilities').resolves({ ...entityTools.ALL_ENTITY_CAPABILITIES })
      sinon.stub(entityTools, 'registerEntityTools').callsFake((server) => {
        server.registerTool('pipeshub_entity_merge', { description: 'Merge.' }, async () => ({ content: [] }))
        server.registerTool('pipeshub_entity_peek', { description: 'Peek.', annotations: { readOnlyHint: true } }, async () => ({ content: [] }))
        return ['pipeshub_entity_merge', 'pipeshub_entity_peek']
      })
      const list = { jsonrpc: '2.0', id: 1, method: 'tools/list' }
      // Not in the catalog (a mount someone forgot to add there): the listing filter still hides it.
      expect((await McpToolCatalog.isWriteTool())('pipeshub_entity_merge'), 'unknown to the catalog').to.equal(false)
      await handleMCPRequest(appConfig)(createMockRequest({ user: { userId: 'w-off', orgId: 'o1' }, body: list }), policyRes({ allowWriteTools: false }), createMockNext())
      expect(removed).to.deep.equal(['pipeshub_entity_merge'])
      expect(Object.keys(tools)).to.include('pipeshub_entity_peek').and.not.include('pipeshub_entity_merge')

      removed = []
      await handleMCPRequest(appConfig)(createMockRequest({ user: { userId: 'w-on', orgId: 'o1' }, body: list }), policyRes(), createMockNext())
      expect(removed, 'write tools on: nothing hidden').to.deep.equal([])
    })

    it('builds the server without chat when an admin turned pipeshub_chat off', async () => {
      await handleMCPRequest(appConfig)(createMockRequest({ user: sessionUser, body: {} }), policyRes({ disabledTools: ['pipeshub_chat'] }), createMockNext())
      expect(createOpts.chat).to.equal(false)
    })

    it('skips the repo check when every code tool is turned off', async () => {
      const fetchStub = sinon.stub(globalThis, 'fetch')
      await handleMCPRequest(appConfig)(
        createMockRequest({ user: { userId: 'cg-all-off', orgId: 'o1' }, body: { jsonrpc: '2.0', id: 1, method: 'tools/list' } }),
        policyRes({ disabledTools: [...CODE_GRAPH_TOOL_NAMES] }),
        createMockNext(),
      )
      const fetched = (input: string | URL | Request): string =>
        typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      expect(fetchStub.getCalls().some((c) => /\/code-graph\/repos$/.test(fetched(c.args[0])))).to.equal(false)
    })

    describe('with the real @pipeshub-ai/mcp package', () => {
      const nm = (p: string): string => path.join(__dirname, '../../../../node_modules', p)
      // The mocha setup mocks the CJS view of the package; load the real ESM files.
      // eslint-disable-next-line @typescript-eslint/no-implied-eval -- ts-node compiles import() to the mocked require()
      const nativeImport = new Function('p', 'return import(p)') as (p: string) => Promise<any>
      let served: any

      beforeEach(async () => {
        const real = await nativeImport(nm('@pipeshub-ai/mcp/esm/mcp-server/server.js'))
        mcpServerExports.createMCPServer = (opts: any) => {
          const built = real.createMCPServer(opts)
          served = built.server
          return built
        }
        sdkTransportExports.StreamableHTTPServerTransport = class {
          async start() {}
          async send() {}
          async close() {}
          async handleRequest() {}
        }
        sinon.stub(globalThis, 'fetch').resolves(new Response(JSON.stringify({ repos: [] }), {
          status: 200, headers: { 'content-type': 'application/json' },
        }))
      })

      const listed = async (policy?: Record<string, unknown>) => {
        await handleMCPRequest(appConfig)(
          createMockRequest({ user: { userId: `real-${Math.random()}`, orgId: 'o1' }, body: { jsonrpc: '2.0', id: 1, method: 'tools/list' } }),
          policyRes(policy),
          createMockNext(),
        )
        const tools = served._registeredTools as Record<string, { enabled: boolean }>
        await served.close()
        return Object.keys(tools).filter((name) => tools[name]!.enabled)
      }
      const WRITE_TOOLS = ['pipeshub_create_collection', 'pipeshub_upload', 'pipeshub_add_web_source']

      it('lists the write tools by default', async () => {
        expect(await listed()).to.include.members([...WRITE_TOOLS, 'pipeshub_search'])
      })

      it('lists no write tool while write tools are off, and keeps chat', async () => {
        const tools = await listed({ allowWriteTools: false })
        expect(tools).to.not.include.any.members(WRITE_TOOLS)
        expect(tools).to.include.members(['pipeshub_search', 'pipeshub_chat'])
      })

      it('does not list a tool an admin turned off', async () => {
        const tools = await listed({ disabledTools: ['pipeshub_download_record'] })
        expect(tools).to.not.include('pipeshub_download_record')
        expect(tools).to.include('pipeshub_search')
      })
    })
  })
})
