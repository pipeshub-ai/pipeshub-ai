import { expect } from 'chai'
import * as fs from 'fs'
import * as path from 'path'
import * as yaml from 'js-yaml'

const SPEC = path.join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml')
const METHODS = ['get', 'post', 'put', 'patch', 'delete']

// The agent harness's internal routes take its own machine credentials.
const HARNESS = ['harnessWorkerCredential', 'harnessAttemptToken', 'harnessGatewayToken']

describe('API docs: internal routes', () => {
  it('name a service credential, never the token of a signed-in user', () => {
    const doc = yaml.load(fs.readFileSync(SPEC, 'utf8')) as {
      paths: Record<string, Record<string, { security?: Record<string, string[]>[] }>>
    }
    const wrong: string[] = []
    let checked = 0
    for (const [route, item] of Object.entries(doc.paths)) {
      if (!route.split('/').includes('internal')) continue
      const allowed = route.startsWith('/agent-harness/internal/') ? HARNESS : ['scopedToken']
      for (const method of METHODS) {
        const operation = item[method]
        if (!operation) continue
        checked += 1
        const schemes = (operation.security ?? []).flatMap((entry) => Object.keys(entry))
        if (schemes.length === 0 || schemes.some((scheme) => !allowed.includes(scheme))) {
          wrong.push(`${method.toUpperCase()} ${route}: ${schemes.join(', ') || 'none'}`)
        }
      }
    }
    expect(checked).to.be.greaterThan(100)
    expect(wrong).to.deep.equal([])
  })
})
