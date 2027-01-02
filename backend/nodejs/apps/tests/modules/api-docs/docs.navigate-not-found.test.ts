import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'

// `GET /connectors/navigate` answers an unknown or unreadable node with an empty 200, but a node its
// listing refuses (one below a record group that hides its children) with 404 "Node not found".
describe('published spec: navigating to a node that cannot be listed', () => {
  const spec: any = yaml.load(
    readFileSync(join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'), 'utf8'),
  )
  const operation = spec.paths['/connectors/navigate'].get

  it('names both reasons for a 404', () => {
    expect(operation.responses['404'].description).to.include('Node not found')
    expect(operation.responses['404'].description).to.include('User not found')
  })

  it('does not promise an empty view for every node that cannot be opened', () => {
    expect(operation.responses['200'].description).to.include('empty view').and.to.include('`404`')
    expect(operation.description).to.include('Node not found')
  })
})
