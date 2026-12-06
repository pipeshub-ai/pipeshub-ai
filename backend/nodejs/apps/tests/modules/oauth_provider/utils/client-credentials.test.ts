import { expect } from 'chai'
import { clientCredentials } from '../../../../src/modules/oauth_provider/utils/client-credentials'
import {
  InvalidClientError,
  InvalidRequestError,
} from '../../../../src/libs/errors/oauth.errors'

const basic = (raw: string): string => `Basic ${Buffer.from(raw).toString('base64')}`
const req = (body: object, authorization?: string): any => ({
  body,
  headers: authorization ? { authorization } : {},
})

describe('clientCredentials', () => {
  it('reads the body when there is no Basic header (client_secret_post)', () => {
    expect(clientCredentials(req({ client_id: 'c', client_secret: 's' }))).to.deep.equal({ clientId: 'c', clientSecret: 's' })
    expect(clientCredentials(req({ client_id: 'c' }, 'Bearer x'))).to.deep.equal({ clientId: 'c', clientSecret: undefined })
  })

  it('reads the Basic header (client_secret_basic), form-decoding both halves', () => {
    const url = 'https://app.example/client.json'
    expect(clientCredentials(req({}, basic(`${encodeURIComponent(url)}:a+b%3Ac`)))).to.deep.equal({ clientId: url, clientSecret: 'a b:c' })
  })

  it('accepts body values equal to the header, and refuses different ones as invalid_request', () => {
    expect(clientCredentials(req({ client_id: 'c', client_secret: 's' }, basic('c:s')))).to.deep.equal({ clientId: 'c', clientSecret: 's' })
    expect(() => clientCredentials(req({ client_id: 'other' }, basic('c:s')))).to.throw(InvalidRequestError)
    expect(() => clientCredentials(req({ client_secret: 'other' }, basic('c:s')))).to.throw(InvalidRequestError)
  })

  it('refuses a malformed escape or a control character in the header as invalid_client', () => {
    expect(() => clientCredentials(req({}, basic('c:%E0%A4%A')))).to.throw(InvalidClientError)
    expect(() => clientCredentials(req({}, basic('c%00:s')))).to.throw(InvalidClientError)
  })

  it('matches the Basic scheme without regard to case (RFC 9110 §11.1)', () => {
    expect(clientCredentials(req({}, `basic ${Buffer.from('c:s').toString('base64')}`))).to.deep.equal({ clientId: 'c', clientSecret: 's' })
  })

  it('falls back to the body for a Basic header with no colon, as before', () => {
    expect(clientCredentials(req({ client_id: 'c' }, basic('nocolon')))).to.deep.equal({ clientId: 'c', clientSecret: undefined })
  })
})
