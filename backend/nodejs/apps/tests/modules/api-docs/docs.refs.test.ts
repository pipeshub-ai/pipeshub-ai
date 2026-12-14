import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'

// Every local `$ref` of the published spec names something that exists: a dangling one fails SDK generation and
// spec validators.
describe('pipeshub-openapi.yaml references', () => {
  const spec: any = yaml.load(
    readFileSync(join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'), 'utf8'),
  )

  const refs = (node: unknown, found: Set<string> = new Set()): Set<string> => {
    if (Array.isArray(node)) node.forEach((item) => refs(item, found))
    else if (node && typeof node === 'object') {
      for (const [key, value] of Object.entries(node)) {
        if (key === '$ref' && typeof value === 'string') found.add(value)
        else refs(value, found)
      }
    }
    return found
  }

  const resolves = (ref: string): boolean => {
    let node: any = spec
    for (const raw of ref.slice(2).split('/')) {
      const key = raw.replace(/~1/g, '/').replace(/~0/g, '~')
      if (!node || typeof node !== 'object' || !(key in node)) return false
      node = node[key]
    }
    return node !== undefined
  }

  it('resolves every local $ref', () => {
    const local = [...refs(spec)].filter((ref) => ref.startsWith('#/'))
    expect(local.length).to.be.greaterThan(0)
    expect(local.filter((ref) => !resolves(ref))).to.deep.equal([])
  })

  it('defines the shared upload refusal the upload routes use', () => {
    expect(spec.components.responses.UploadTooLarge).to.be.an('object')
    for (const path of ['/skills/import/upload/save', '/skills/{name}/resource/file']) {
      const operation = spec.paths[path].post ?? spec.paths[path].put
      expect(operation.responses['413'].$ref, path).to.equal('#/components/responses/UploadTooLarge')
    }
  })

  it('lists files and digest as always present in a skill import preview', () => {
    expect(spec.components.schemas.SkillImportPreview.required).to.include.members(['files', 'digest'])
  })
})
