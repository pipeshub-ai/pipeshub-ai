import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { z } from 'zod'
import {
  CODE_GRAPH_INSTRUCTIONS,
  CODE_GRAPH_TOOL_NAMES,
  callerHasCodeRepos,
  registerCodeGraphToolDefinitions,
  ToolRegistrar,
} from '../../../src/modules/mcp/code-graph.tools'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config'

type Registered = { config: any; handler: (args: any) => Promise<any> }

function register(): Map<string, Registered> {
  const tools = new Map<string, Registered>()
  const server: ToolRegistrar = {
    registerTool: (name, config, handler) => { tools.set(name, { config, handler }) },
  }
  registerCodeGraphToolDefinitions(server, {
    aiBackend: 'http://query:8000',
    authorization: 'Bearer caller-token',
  })
  return tools
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

describe('MCP code-graph tools', () => {
  beforeEach(() => registerAppUpstreams({ aiBackend: 'http://query:8000' }))
  afterEach(() => registerUpstreams({}))

  let fetchStub: sinon.SinonStub

  beforeEach(() => {
    fetchStub = sinon.stub(globalThis, 'fetch')
  })

  afterEach(() => sinon.restore())

  it('registers every tool read-only', () => {
    const tools = register()
    expect([...tools.keys()]).to.deep.equal([...CODE_GRAPH_TOOL_NAMES])
    for (const { config } of tools.values()) {
      expect(config.annotations.readOnlyHint).to.equal(true)
      expect(config.annotations.destructiveHint).to.equal(false)
    }
  })

  it('says when to use each tool, what it returns and what comes next, in a short description', () => {
    for (const [name, { config }] of register()) {
      const d: string = config.description
      expect(d.length, name).to.be.below(1100)
      expect(d.startsWith('Use '), name).to.equal(true)
      expect(d.indexOf('Next:'), name).to.be.greaterThan(0)
    }
    expect(register().get('pipeshub_code_impact')!.config.description.startsWith('Use first')).to.equal(true)
  })

  it('asks for a text search only where the result says the server search was cut', () => {
    const tools = register()
    for (const [name, { config }] of tools) {
      expect(config.description, name).to.not.include('at each level')
    }
    for (const name of ['pipeshub_code_neighbours', 'pipeshub_code_impact', 'pipeshub_code_impact_of_diff']) {
      const d: string = tools.get(name)!.config.description
      expect(d, name).to.include('server also searches')
      expect(d, name).to.include('only when `unlinked_call_sites.truncated` is true')
    }
    for (const name of ['pipeshub_code_path', 'pipeshub_code_entry_points']) {
      expect(tools.get(name)!.config.description, name).to.not.include('server also searches')
    }
    expect(CODE_GRAPH_INSTRUCTIONS).to.not.include('`complete: false`')
  })

  it('tells the agent to run impact and grep only on truncated call sites or a non-call use, in a short paragraph', () => {
    const skill = CODE_GRAPH_INSTRUCTIONS.split('\n\n').find((p) => p.includes('grep only if'))!
    expect(skill.length).to.be.below(600)
    expect(skill).to.include('call pipeshub_code_impact')
    expect(skill).to.include('read only what it lists')
    expect(skill.replace(/\s+/g, ' ')).to.include('grep only if they are `truncated`')
    expect(skill).to.include('used as a value') // call edges and the call-text scan see calls only
  })

  it('takes edge_types for impact, refuses an unknown one, and forwards it', async () => {
    const tool = register().get('pipeshub_code_impact')!
    const schema = z.object(tool.config.inputSchema)
    const target = { repo: 'x/y', file_path: 'a.py', qualified_name: 'function:a' }
    expect(schema.safeParse({ ...target, edge_types: ['CALLS', 'OVERRIDES'] }).success).to.equal(true)
    expect(schema.safeParse({ ...target, edge_types: ['CALLZ'] }).success).to.equal(false)
    expect(schema.safeParse({ ...target, edge_types: 'CALLS' }).success).to.equal(false)
    expect(schema.safeParse(target).success).to.equal(true)
    fetchStub.resolves(jsonResponse(200, {}))
    await tool.handler({ ...target, edge_types: ['CALLS'] })
    expect(JSON.parse(fetchStub.firstCall.args[1].body).edge_types).to.deep.equal(['CALLS'])
  })

  it('takes offset for impact and search, refuses a negative one, and forwards it', async () => {
    for (const [name, args] of [
      ['pipeshub_code_impact', { repo: 'x/y', file_path: 'a.py', qualified_name: 'function:a' }],
      ['pipeshub_code_search', { repo: 'x/y', pattern: 'a' }],
    ] as const) {
      const tool = register().get(name)!
      const schema = z.object(tool.config.inputSchema)
      expect(schema.safeParse({ ...args, offset: 500 }).success, name).to.equal(true)
      expect(schema.safeParse({ ...args, offset: -1 }).success, name).to.equal(false)
      expect(schema.safeParse({ ...args, offset: 1.5 }).success, name).to.equal(false)
      fetchStub.resolves(jsonResponse(200, {}))
      await tool.handler({ ...args, offset: 500 })
      expect(JSON.parse(fetchStub.lastCall.args[1].body).offset, name).to.equal(500)
    }
  })

  it("forwards the caller's own token to the query service", async () => {
    fetchStub.resolves(jsonResponse(200, { neighbors: [], repo: 'acme/shop' }))
    const result = await register().get('pipeshub_code_neighbours')!.handler({
      repo: 'acme/shop', file_path: 'app/main.py', direction: 'inbound',
    })

    const [url, init] = fetchStub.firstCall.args
    expect(url).to.equal('http://query:8000/api/v1/code-graph/neighbours')
    expect(init.method).to.equal('POST')
    expect(init.headers.authorization).to.equal('Bearer caller-token')
    expect(JSON.parse(init.body)).to.deep.equal({
      repo: 'acme/shop', file_path: 'app/main.py', direction: 'inbound',
    })
    expect(result.isError).to.equal(undefined)
    expect(JSON.parse(result.content[0].text).repo).to.equal('acme/shop')
  })

  it('lists repos with a GET and no body', async () => {
    fetchStub.resolves(jsonResponse(200, { repos: [] }))
    await register().get('pipeshub_code_repos')!.handler({})
    const [url, init] = fetchStub.firstCall.args
    expect(url).to.equal('http://query:8000/api/v1/code-graph/repos')
    expect(init.method).to.equal('GET')
    expect(init.body).to.equal(undefined)
  })

  it('marks a refused or failed call as an error and keeps its message', async () => {
    fetchStub.resolves(jsonResponse(404, { error: 'No indexed repository you can read matches' }))
    const result = await register().get('pipeshub_code_read')!.handler({ repo: 'x/y', file_path: 'a.py' })
    expect(result.isError).to.equal(true)
    expect(result.content[0].text).to.include('No indexed repository')
  })

  it("hands an unavailable answer's Retry-After to the agent as retry_after_s", async () => {
    fetchStub.resolves(new Response(JSON.stringify({ error: 'graph unavailable' }), {
      status: 503,
      headers: { 'content-type': 'application/json', 'retry-after': '5' },
    }))
    const result = await register().get('pipeshub_code_read')!.handler({ repo: 'x/y', file_path: 'a.py' })
    expect(result.isError).to.equal(true)
    expect(JSON.parse(result.content[0].text)).to.deep.equal({ error: 'graph unavailable', retry_after_s: 5 })
  })

  it('adds no retry_after_s without a Retry-After', async () => {
    fetchStub.resolves(jsonResponse(503, { error: 'graph unavailable' }))
    const result = await register().get('pipeshub_code_read')!.handler({ repo: 'x/y', file_path: 'a.py' })
    expect(JSON.parse(result.content[0].text)).to.deep.equal({ error: 'graph unavailable' })
  })

  it('reports an error payload in a 200 as an error', async () => {
    fetchStub.resolves(jsonResponse(200, { error: 'a.py is a test file' }))
    const result = await register().get('pipeshub_code_read')!.handler({ repo: 'x/y', file_path: 'a.py' })
    expect(result.isError).to.equal(true)
  })

  it('turns a transport failure into an error result instead of throwing', async () => {
    fetchStub.rejects(new Error('ECONNREFUSED'))
    const result = await register().get('pipeshub_code_path')!.handler({
      repo: 'x/y', file_path_a: 'a.py', qualified_name_a: 'function:a',
      file_path_b: 'b.py', qualified_name_b: 'function:b',
    })
    expect(result.isError).to.equal(true)
    expect(result.content[0].text).to.include('code graph unavailable')
  })

  it('requires repo where no record id can stand in for it', () => {
    const tools = register()
    for (const name of [
      'pipeshub_code_symbols',
      'pipeshub_code_path',
      'pipeshub_code_search',
      'pipeshub_code_semantic_search',
      'pipeshub_code_entry_points',
      'pipeshub_code_impact_of_diff',
    ]) {
      const schema = z.object(tools.get(name)!.config.inputSchema)
      expect(schema.safeParse({}).success, name).to.equal(false)
    }
    const read = z.object(tools.get('pipeshub_code_read')!.config.inputSchema)
    expect(read.safeParse({ record_id: 'r1' }).success).to.equal(true)
    for (const lines of ['abc', '40-', '-80', '40-80-90', '40..80', 'a:b', '40 80', '']) {
      expect(read.safeParse({ record_id: 'r1', lines }).success, lines).to.equal(false)
    }
  })

  it('takes a line range written as a list, a:b or one line and sends it as "a-b"', async () => {
    const read = register().get('pipeshub_code_read')!
    const schema = z.object(read.config.inputSchema)
    fetchStub.callsFake(async () => jsonResponse(200, {}))
    for (const [lines, sent] of [
      ['40-80', '40-80'], ['[40, 80]', '40-80'], ['40,80', '40-80'],
      ['40:80', '40-80'], ['195', '195-195'], ['[195]', '195-195'],
    ]) {
      expect(schema.safeParse({ record_id: 'r1', lines }).success, lines).to.equal(true)
      await read.handler({ repo: 'x/y', file_path: 'a.py', lines })
      expect(JSON.parse(fetchStub.lastCall.args[1].body).lines, lines).to.equal(sent)
    }
  })

  it('returns read code as plain numbered lines, then the metadata', async () => {
    fetchStub.resolves(jsonResponse(200, {
      file_path: 'a.py', lines: '9-11', truncated: true,
      next: "Stopped at line 11 (max_lines=3). Continue with lines='12-20', or raise max_lines.",
      blocks: [{ qualified_name: 'function:f', kind: 'function', start_line: 9, end_line: 11,
        code: 'def f():\n    s = "a\\tb"\n    return s' }],
    }))
    const result = await register().get('pipeshub_code_read')!.handler({ repo: 'x/y', file_path: 'a.py' })
    const text: string = result.content[0].text
    expect(result.isError).to.equal(undefined)
    expect(text).to.include([
      'function:f lines 9-11:',
      ' 9\tdef f():',
      '10\t    s = "a\\tb"',
      '11\t    return s',
    ].join('\n'))
    const meta = JSON.parse(text.slice(text.lastIndexOf('\n') + 1))
    expect(meta.blocks).to.deep.equal([
      { qualified_name: 'function:f', kind: 'function', start_line: 9, end_line: 11 },
    ])
    expect(meta.truncated).to.equal(true)
    expect(meta.next).to.include("lines='12-20'")
  })

  it('keeps a blank last row of a requested range', async () => {
    // def f():\n    x = 1\n\n    return x\n read at lines 2-3: the range reader joins rows with no terminator.
    fetchStub.resolves(jsonResponse(200, {
      file_path: 'a.py', lines: '2-3', truncated: false,
      blocks: [{ qualified_name: 'function:f', kind: 'function', start_line: 2, end_line: 3, code: '    x = 1\n' }],
    }))
    const text: string = (await register().get('pipeshub_code_read')!.handler(
      { repo: 'x/y', file_path: 'a.py', lines: '2-3' })).content[0].text
    expect(text).to.include('function:f lines 2-3:\n2\t    x = 1\n3\t\n\n{')
  })

  it('keeps a blank last row of a whole-file indexed-text read', async () => {
    // alpha\n\nomega read with max_lines=2: the text reader joins rows too, and lines is null.
    fetchStub.resolves(jsonResponse(200, {
      file_path: 'a.txt', lines: null, source: 'indexed_text', truncated: true,
      blocks: [{ qualified_name: null, kind: 'text', start_line: 1, end_line: 2, code: 'alpha\n' }],
    }))
    const text: string = (await register().get('pipeshub_code_read')!.handler(
      { repo: 'x/y', file_path: 'a.txt', max_lines: 2 })).content[0].text
    expect(text).to.include('lines 1-2:\n1\talpha\n2\t\n\n{')
  })

  it('numbers a symbol read and each whole-file block from its own start line', async () => {
    fetchStub.resolves(jsonResponse(200, {
      file_path: 'a.py', qualified_name: 'method:C.m', start_line: 98, end_line: 100,
      code: 'def m(self):\n    pass\n',
    }))
    const tool = register().get('pipeshub_code_read')!
    let text: string = (await tool.handler({ repo: 'x/y', file_path: 'a.py', qualified_name: 'method:C.m' })).content[0].text
    expect(text).to.include('method:C.m lines 98-99:\n98\tdef m(self):\n99\t    pass\n\n{')
    expect(text).to.not.include('"code"')
    expect(JSON.parse(text.slice(text.lastIndexOf('\n') + 1)).start_line).to.equal(98)

    fetchStub.resolves(jsonResponse(200, {
      file_path: 'a.py', lines: null, truncated: false,
      blocks: [
        { qualified_name: 'import:x', start_line: 1, end_line: 1, code: 'import x' },
        { qualified_name: 'function:g', start_line: 3, end_line: 4, code: 'def g():\n    return 1' },
      ],
    }))
    text = (await tool.handler({ repo: 'x/y', file_path: 'a.py' })).content[0].text
    expect(text).to.include('import:x lines 1-1:\n1\timport x\n\nfunction:g lines 3-4:\n3\tdef g():\n4\t    return 1')
  })

  it('keeps JSON for a read with no code and for an error', async () => {
    const tool = register().get('pipeshub_code_read')!
    const empty = { file_path: 'a.py', lines: '900-910', blocks: [], note: 'No source at lines 900-910.' }
    fetchStub.resolves(jsonResponse(200, empty))
    let result = await tool.handler({ repo: 'x/y', file_path: 'a.py', lines: '900-910' })
    expect(JSON.parse(result.content[0].text)).to.deep.equal(empty)
    fetchStub.resolves(jsonResponse(200, { error: 'No stored content', code: 'x' }))
    result = await tool.handler({ repo: 'x/y', file_path: 'a.py' })
    expect(JSON.parse(result.content[0].text).error).to.equal('No stored content')
  })

  it('names the MCP tools in guidance, never in returned code', async () => {
    fetchStub.resolves(jsonResponse(200, {
      note: 'Call get_neighbour on each `chain` entry next before read_code.',
      code: 'def read_code(): pass',
    }))
    const result = await register().get('pipeshub_code_neighbours')!.handler({ repo: 'x/y', file_path: 'a.py' })
    const out = JSON.parse(result.content[0].text)
    expect(out.note).to.equal('Call pipeshub_code_neighbours on each `chain` entry next before pipeshub_code_read.')
    expect(out.code).to.equal('def read_code(): pass')
  })

  it("names the MCP tools in a coverage gap's note", async () => {
    fetchStub.resolves(jsonResponse(200, {
      neighbors: [],
      coverage: { languages: ['ruby'], note: 'Confirm with search and read_code.' },
    }))
    const result = await register().get('pipeshub_code_neighbours')!.handler({ repo: 'x/y', file_path: 'a.rb' })
    const out = JSON.parse(result.content[0].text)
    expect(out.coverage).to.deep.equal({
      languages: ['ruby'], note: 'Confirm with search and pipeshub_code_read.',
    })
  })

  it('renames the outline, impact and entry_points tools in guidance too', async () => {
    fetchStub.resolves(jsonResponse(200, {
      next: 'Run impact on that symbol alone, then outline or entry_points.',
    }))
    const result = await register().get('pipeshub_code_impact')!.handler({ repo: 'x/y', file_path: 'a.py' })
    expect(JSON.parse(result.content[0].text).next).to.equal(
      'Run pipeshub_code_impact on that symbol alone, then pipeshub_code_outline or ' +
        'pipeshub_code_entry_points.',
    )
  })

  it('bounds the patch impact_of_diff takes', async () => {
    const tool = register().get('pipeshub_code_impact_of_diff')!;
    const schema = z.object(tool.config.inputSchema);
    expect(
      schema.safeParse({ repo: 'x/y', patch: '--- a/a.py\n+++ b/a.py\n' })
        .success,
    ).to.equal(true);
    expect(schema.safeParse({ repo: 'x/y', patch: '' }).success).to.equal(
      false,
    );
    expect(
      schema.safeParse({ repo: 'x/y', patch: 'x'.repeat(2_000_001) }).success,
    ).to.equal(false);
  });

  it('forwards each new tool to its own route', async () => {
    const tools = register()
    const routes: Record<string, string> = {
      pipeshub_code_search: '/search',
      pipeshub_code_semantic_search: '/semantic-search',
      pipeshub_code_outline: '/outline',
      pipeshub_code_impact: '/impact',
      pipeshub_code_entry_points: '/entry-points',
      pipeshub_code_impact_of_diff: '/impact-of-diff',
      pipeshub_code_history: '/history',
    }
    for (const [name, route] of Object.entries(routes)) {
      fetchStub.resetHistory()
      fetchStub.resolves(jsonResponse(200, {}))
      await tools.get(name)!.handler({ repo: 'acme/shop' })
      expect(fetchStub.firstCall.args[0], name).to.equal(
        `http://query:8000/api/v1/code-graph${route}`,
      )
    }
    const search = z.object(tools.get('pipeshub_code_search')!.config.inputSchema)
    expect(search.safeParse({ repo: 'acme/shop', pattern: 'x', mode: 'grep' }).success)
      .to.equal(false)
  })

  describe('callerHasCodeRepos', () => {
    const deps = { aiBackend: 'http://query:8000', authorization: 'Bearer caller-token' }

    it("asks the repo listing with the caller's token and caches the answer", async () => {
      fetchStub.resolves(jsonResponse(200, { repos: [{ repo: 'acme/shop' }] }))
      expect(await callerHasCodeRepos(deps, 'org:has-repos')).to.equal(true)
      expect(await callerHasCodeRepos(deps, 'org:has-repos')).to.equal(true)
      expect(fetchStub.callCount).to.equal(1)
      const [url, init] = fetchStub.firstCall.args
      expect(url).to.equal('http://query:8000/api/v1/code-graph/repos')
      expect(init.headers.authorization).to.equal('Bearer caller-token')
    })

    it('is false when the caller can read no repo', async () => {
      fetchStub.resolves(jsonResponse(200, { repos: [] }))
      expect(await callerHasCodeRepos(deps, 'org:no-repos')).to.equal(false)
    })

    it('is false when the token is refused', async () => {
      fetchStub.resolves(jsonResponse(403, { detail: 'Insufficient scope' }))
      expect(await callerHasCodeRepos(deps, 'org:refused')).to.equal(false)
    })

    it('is true, and not cached, when the query service cannot answer', async () => {
      fetchStub.onFirstCall().resolves(jsonResponse(503, { error: 'graph unavailable' }))
      fetchStub.onSecondCall().rejects(new Error('ECONNREFUSED'))
      fetchStub.onThirdCall().resolves(jsonResponse(200, { repos: [] }))
      expect(await callerHasCodeRepos(deps, 'org:down')).to.equal(true)
      expect(await callerHasCodeRepos(deps, 'org:down')).to.equal(true)
      expect(await callerHasCodeRepos(deps, 'org:down')).to.equal(false)
    })
  })
})
