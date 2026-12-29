/** The attributes a custom source declares are stored; no search and no list of attributes takes or names one yet. */
import 'reflect-metadata'
import { expect } from 'chai'
import { Container } from 'inversify'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import { createSemanticSearchRouter } from '../../../src/modules/enterprise_search/routes/es.routes'
import { enterpriseSearchSearchSchema } from '../../../src/modules/enterprise_search/validators/es_validators'

describe('attributes of a custom source cannot be asked about yet', () => {
  it('a search refuses filters.where', () => {
    const asked = (filters: Record<string, unknown>) => enterpriseSearchSearchSchema.safeParse({ body: { query: 'renewals', filters }, params: {}, query: {}, headers: {} })
    expect(asked({}).success).to.equal(true)
    const refused = asked({ where: [{ field: 'crm-1/region', in: ['emea'] }] })
    expect(refused.success).to.equal(false)
    expect(refused.error!.issues.map((i) => i.path.join('.'))).to.deep.equal(['body.filters.where'])
  })

  it('there is no route that lists or suggests them', () => {
    const container = new Container()
    const seen: string[] = []
    container.bind<any>('AppConfig').toConstantValue({})
    container.bind<any>('AuthMiddleware').toConstantValue({ authenticate: () => undefined, scopedTokenValidator: () => () => undefined })
    const router = createSemanticSearchRouter(container) as unknown as { stack: Array<{ route?: { path: string; methods: Record<string, boolean> } }> }
    for (const { route } of router.stack) if (route) seen.push(...Object.keys(route.methods).map((m) => `${m} ${route.path}`))
    expect(seen).to.include('post /')
    expect(seen.filter((r) => /attribut/i.test(r))).to.deep.equal([])
  })

  it('the API description names neither, and says it in the capabilities', () => {
    const spec = yaml.load(readFileSync(join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8')) as any
    expect(Object.keys(spec.paths).filter((p) => p.startsWith('/search') && /attribut/i.test(p))).to.deep.equal([])
    const said = spec.components.schemas.IngestCapabilities.properties
    expect(said).to.have.keys(['groups', 'orgGrants', 'fullSync', 'listFiles', 'attributes', 'attributeFilters', 'uploads', 'combineAll'])
  })
})
