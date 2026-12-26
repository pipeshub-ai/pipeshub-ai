import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'

type Node = Record<string, any>

const SPEC = join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
const spec = yaml.load(readFileSync(SPEC, 'utf8')) as Node

// The speech service answers a missing or null `text` with its own 400 ("text is required"), never a 422: a schema
// that lists `text` as required tells generated clients and validators the opposite.
describe('POST /chat/speak: the body schema agrees with the route on text', () => {
  const schema = spec.components.schemas.SpeakRequest as Node
  const op = spec.paths['/chat/speak'].post as Node

  it('leaves text out of required and lets it be null', () => {
    expect(schema.required ?? []).to.not.include('text')
    expect(schema.properties.text.nullable).to.equal(true)
  })

  it('names the 400 for a missing, null, empty or blank text, and no 422 for a missing one', () => {
    expect(op.responses['400'].description).to.include('missing, null, empty or only whitespace ("text is required")')
    expect(schema.properties.text.description).to.include('A missing,\nnull, empty or whitespace-only `text` is answered `400`')
    expect(schema.properties.text.description.replace(/\s+/g, ' ')).to.not.include('a missing or non-string `text` is answered `422`')
  })
})
