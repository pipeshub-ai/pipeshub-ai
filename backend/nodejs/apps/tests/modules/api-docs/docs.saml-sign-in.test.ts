import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'

// The published SAML sign-in contract says what a client must send for the sign-in to finish,
// and what an admin must register, as the routes behave.
describe('published spec: SAML sign-in', () => {
  const spec: any = yaml.load(
    readFileSync(join(__dirname, '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'), 'utf8'),
  )

  // The route still redirects without client or code_challenge (only sessionToken is refused), so
  // neither is marked required; the description says the sign-in then cannot finish.
  it('says /saml/signIn without client and code_challenge ends in sign_in_restart', () => {
    const op = spec.paths['/saml/signIn'].get
    const required = op.parameters.filter((p: any) => p.required).map((p: any) => p.name)
    expect(required).to.deep.equal(['sessionToken'])
    expect(op.description).to.include('sign_in_restart')
  })

  it('requires SAMLResponse in the callback form; RelayState stays optional', () => {
    const schema =
      spec.paths['/saml/signIn/callback'].post.requestBody.content['application/x-www-form-urlencoded'].schema
    expect(schema.required).to.deep.equal(['SAMLResponse'])
  })

  it('gives the entity ID fallbacks in the order the server uses them, and says to register what the API returns', () => {
    const order = /`SAML_SP_ENTITY_ID`, else `FRONTEND_PUBLIC_URL`, else `pipeshub`/
    const callback = spec.paths['/saml/signIn/callback'].post.description
    expect(callback).to.match(order)
    expect(callback).to.include('Register the')
    for (const path of ['/configurationManager/authConfig/sso', '/configurationManager/internal/authConfig/sso']) {
      const props = spec.paths[path].get.responses['200'].content['application/json'].schema.properties
      expect(props.spEntityId.description).to.match(order)
      expect(props.acsUrl.description).to.include('saved public endpoint')
    }
  })

  it('says a step SAML leaves empty offers password, and one with another method gets none', () => {
    const read = spec.paths['/orgAuthConfig/authMethods'].get.description
    expect(read).to.include('offers `password` in its place instead; one with another method left gets no')
  })

  it('says a held-back SAML entry is kept only when the saved and the new policy are one step each', () => {
    const op = spec.paths['/orgAuthConfig/updateAuthMethod'].post
    expect(op.description).to.include('both the saved policy and the new one have one step')
    expect(op.responses['400'].description).to.include('the saved policy or the new one')
  })
})
