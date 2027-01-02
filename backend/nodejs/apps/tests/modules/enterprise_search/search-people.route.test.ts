import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Container } from 'inversify'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import { AIServiceCommand, SOURCES_LEFT_OUT_HEADER } from '../../../src/libs/commands/ai_service/ai.service.command'
import { ValidationMiddleware } from '../../../src/libs/middlewares/validation.middleware'
import { registerUpstreams } from '../../../src/libs/http/upstream-call'
import { HttpMethod } from '../../../src/libs/enums/http-methods.enum'
import { searchPeople } from '../../../src/modules/enterprise_search/controller/exact_search.controller'
import { enterpriseSearchPeopleSchema } from '../../../src/modules/enterprise_search/validators/es_validators'
import { createSemanticSearchRouter } from '../../../src/modules/enterprise_search/routes/es.routes'

const appConfig: any = { aiBackend: 'http://ai:8000' }

const validate = async (query: Record<string, unknown>) => {
  const req: any = { body: {}, query, params: {}, headers: {} }
  let error: any
  await ValidationMiddleware.validate(enterpriseSearchPeopleSchema)(req, {} as any, (e?: any) => { error = e })
  return { req, error }
}

describe('GET /search/people', () => {
  afterEach(() => {
    sinon.restore()
    registerUpstreams({})
  })

  it('forwards and validates q, limit, agentKey, connectorIds, members', async () => {
    const sent: Array<{ uri: string; method: string; query: unknown; body: unknown }> = []
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
      sent.push({ uri: this.uri, method: this.method, query: this.queryParams, body: this.body })
      return { statusCode: 200, data: [{ id: 'u-1', name: 'Priya Shah', isCurrentUser: false }] } as any
    })

    const { req, error } = await validate({ q: 'pri', agentKey: 'ag-1', role: 'editor', limit: '5', connectorIds: 'app-1,kb-2', members: 'true', orgId: 'other', userId: 'x' })
    expect(error).to.equal(undefined)
    expect(req.query.limit).to.equal(5)
    req.headers = { authorization: 'Bearer t' }
    const res: any = { statusCode: 0 }
    res.status = (c: number) => { res.statusCode = c; return res }
    res.json = (d: unknown) => { res.payload = d; return res }
    let failed: unknown
    await searchPeople(appConfig)(req, res, (e: unknown) => { failed = e })
    expect(failed).to.equal(undefined)
    expect(res.statusCode).to.equal(200)
    expect(res.payload).to.deep.equal([{ id: 'u-1', name: 'Priya Shah', isCurrentUser: false }])
    expect(sent).to.have.length(1)
    expect(sent[0]!.uri).to.equal('http://ai:8000/api/v1/search/people')
    expect(sent[0]!.method).to.equal(HttpMethod.GET)
    // only the five named parameters; an org or user in the query never reaches the AI service
    expect(sent[0]!.query).to.deep.equal({ q: 'pri', agentKey: 'ag-1', role: 'editor', limit: 5, connectorIds: 'app-1,kb-2', members: 'true' })
    expect(sent[0]!.body).to.equal(undefined)

    // an empty answer passes through as an empty list
    ;(AIServiceCommand.prototype.execute as sinon.SinonStub).callsFake(async () => ({ statusCode: 200, data: [] }) as any)
    await searchPeople(appConfig)(req, res, () => undefined)
    expect(res.payload).to.deep.equal([])
  })

  // Through the real command, as the AI service answers it.
  for (const said of ['true', undefined, 'false']) {
    it(`${said === 'true' ? 'passes on' : 'adds no'} word that a source was left out of the list (${said})`, async () => {
      registerUpstreams({ query: [appConfig.aiBackend] })
      sinon.stub(globalThis, 'fetch').resolves(new Response('[]', {
        status: 200,
        headers: { 'content-type': 'application/json', ...(said ? { 'X-Pipeshub-Sources-Left-Out': said } : {}) },
      }))
      const set: Record<string, string> = {}
      const res: any = { setHeader: (name: string, value: string) => { set[name] = value } }
      res.status = () => res
      res.json = (d: unknown) => { res.payload = d; return res }
      let failed: unknown
      await searchPeople(appConfig)({ query: { q: 'pri' }, headers: {} } as any, res, (e: unknown) => { failed = e })
      expect(failed).to.equal(undefined)
      expect(res.payload).to.deep.equal([])
      expect(set).to.deep.equal(said === 'true' ? { [SOURCES_LEFT_OUT_HEADER]: 'true' } : {})
    })
  }

  for (const [what, query] of [
    ['one character', { q: 'p' }],
    ['one character with spaces', { q: '  p  ' }],
    ['a limit over 20', { q: 'pri', limit: '21' }],
    ['a limit of 0', { q: 'pri', limit: '0' }],
    ['a role outside the facets', { q: 'pri', role: 'creator' }],
    ['an agent key with a slash', { q: 'pri', agentKey: '../x' }],
    ['a q over 200 characters', { q: 'p'.repeat(201) }],
    ['connector ids with a space', { q: 'pri', connectorIds: 'app 1' }],
    ['connector ids with a slash', { q: 'pri', connectorIds: '../x' }],
    ['more than 100 connector ids', { q: 'pri', connectorIds: Array.from({ length: 101 }, (_, i) => `a${i}`).join(',') }],
    ['connector ids over 8000 characters', { q: 'pri', connectorIds: 'a'.repeat(8001) }],
    ['members not a boolean', { q: 'pri', members: 'yes' }],
  ] as const) {
    it(`refuses ${what} with a 400`, async () => {
      const { error } = await validate(query as Record<string, unknown>)
      expect(error, what).to.not.equal(undefined)
      expect(error.statusCode).to.equal(400)
    })
  }

  for (const query of [{}, { q: '' }, { q: 'pr' }, { q: "o'brien; DROP" }, { q: 'pri', limit: '20' },
    { q: 'pri', connectorIds: 'app-1' }, { q: 'pri', connectorIds: Array.from({ length: 100 }, (_, i) => `a${i}`).join(',') }]) {
    it(`accepts ${JSON.stringify(query)}`, async () => {
      expect((await validate(query)).error).to.equal(undefined)
    })
  }

  it('turns an AI service outage into an error, never an empty list', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({ statusCode: 503, data: { detail: 'try again' } } as any)
    const req: any = { query: { q: 'pri' }, headers: {} }
    const res: any = { status: sinon.stub().returnsThis(), json: sinon.stub() }
    let failed: any
    await searchPeople(appConfig)(req, res, (e: unknown) => { failed = e })
    expect(failed).to.be.instanceOf(Error)
    expect(res.json.called).to.equal(false)
  })

  it('is registered with the search scopes above /:searchId', () => {
    const container = new Container()
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (_r: any, _s: any, n: any) => n(),
      scopedTokenValidator: () => (_r: any, _s: any, n: any) => n(),
    } as any)
    container.bind('AppConfig').toConstantValue(appConfig)
    const router = createSemanticSearchRouter(container)
    const gets = router.stack.filter((l: any) => l.route?.methods.get).map((l: any) => l.route.path)
    expect(gets).to.include('/people')
    expect(gets.indexOf('/people')).to.be.lessThan(gets.indexOf('/:searchId'))
    const layer: any = router.stack.find((l: any) => l.route?.path === '/people')
    const requireScopes = layer.route.stack[1].handle
    const next = sinon.spy()
    requireScopes({ user: { isOAuth: true, oauthScopes: ['openid'] } }, {}, next)
    expect(next.firstCall.args[0]).to.be.instanceOf(Error)
  })

  it('matches the published spec: the same parameters and bounds, behind the semantic scopes', () => {
    const spec: any = yaml.load(
      readFileSync(join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'), 'utf8'),
    )
    const op = spec.paths['/search/people'].get
    const params = Object.fromEntries(op.parameters.map((p: any) => [p.name, p]))
    expect(Object.keys(params).sort()).to.deep.equal(Object.keys(enterpriseSearchPeopleSchema.shape.query.shape).sort())
    expect(params.limit.schema.maximum).to.equal(20)
    expect(params.q.schema.maxLength).to.equal(200)
    expect(params.role.schema.enum).to.deep.equal(['author', 'editor'])
    expect(params.connectorIds.schema.maxLength).to.equal(8000)
    expect(params.members.schema.type).to.equal('boolean')
    expect(op.security).to.deep.include({ oauth2: ['semantic:read'] })
    expect(Object.keys(op.responses['200'].headers).map((name) => name.toLowerCase())).to.deep.equal([SOURCES_LEFT_OUT_HEADER])
    expect(op.responses['200'].content['application/json'].schema.items.$ref).to.equal('#/components/schemas/PersonOption')
    expect(Object.keys(spec.components.schemas.PersonOption.properties).sort()).to.deep.equal(['id', 'isCurrentUser', 'linked', 'name'])
  })
})
