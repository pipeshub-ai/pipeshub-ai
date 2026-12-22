import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'

// POST /configurationManager/aiModelsConfig answers a failed model check with the provider's reason and an honest
// status (cm_controller.ts throwUnlessHealthy). The published contract has to list every status it can answer.
describe('published spec: POST /configurationManager/aiModelsConfig failed model check', () => {
  const spec: any = yaml.load(
    readFileSync(join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'), 'utf8'),
  )
  const op = spec.paths['/configurationManager/aiModelsConfig'].post

  it('documents 400, 502, 503 and 504 with the error body', () => {
    for (const status of ['400', '502', '503', '504']) {
      expect(op.responses[status], status).to.not.equal(undefined)
      expect(op.responses[status].content['application/json'].schema.$ref).to.equal('#/components/schemas/ErrorResponse')
    }
  })

  it('names error.reason and error.reasonCode and no longer says every failed check is a 500', () => {
    expect(op.description).to.not.match(/failing check answers\s+500/)
    expect(op.responses['400'].description).to.include('error.reason')
    expect(op.responses['400'].description).to.include('error.reasonCode')
  })

  it('has the reason property in the shared error body', () => {
    const props = spec.components.schemas.ErrorResponse.properties.error.properties
    expect(props.reason.type).to.equal('string')
  })
})
