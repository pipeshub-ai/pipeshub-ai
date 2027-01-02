import 'reflect-metadata'
import { expect } from 'chai'
import {
  clearClientLogoCache,
  clientLogoDataUri,
} from '../../../../src/modules/oauth_provider/services/client-logo'
import { setClientImageGetter } from '../../../../src/modules/oauth_provider/services/client_metadata_document'

const PNG = Buffer.concat([
  Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
  Buffer.from('rest-of-png'),
])
const JPEG = Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10])
const GIF = Buffer.from('GIF89a....')
const WEBP = Buffer.concat([Buffer.from('RIFF'), Buffer.alloc(4), Buffer.from('WEBPVP8 ')])
const SVG = Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
const LOGO = 'https://persistent.oaistatic.com/sonic/misc/openai-logo.png'

describe('client-logo', () => {
  let calls: { url: string; maxBytes: number }[]
  const serve = (body: Buffer | Error) =>
    setClientImageGetter(async (url, maxBytes) => {
      calls.push({ url: url.toString(), maxBytes })
      if (body instanceof Error) throw body
      return body
    })

  beforeEach(() => {
    calls = []
    clearClientLogoCache()
  })
  afterEach(() => setClientImageGetter())

  it('takes PNG, JPEG, GIF and WebP by their first bytes, and nothing else', async () => {
    const typeOf = async (body: Buffer) => {
      clearClientLogoCache()
      serve(body)
      return (await clientLogoDataUri(LOGO))?.split(';')[0]
    }
    expect(await typeOf(PNG)).to.equal('data:image/png')
    expect(await typeOf(JPEG)).to.equal('data:image/jpeg')
    expect(await typeOf(GIF)).to.equal('data:image/gif')
    expect(await typeOf(WEBP)).to.equal('data:image/webp')
    expect(await typeOf(SVG)).to.be.undefined
    expect(await typeOf(Buffer.from('<html>'))).to.be.undefined
    expect(await typeOf(Buffer.alloc(0))).to.be.undefined
  })

  it('serves the logo inline as a data URI of the type its bytes show', async () => {
    serve(PNG)
    const uri = await clientLogoDataUri(LOGO)
    expect(uri).to.equal(`data:image/png;base64,${PNG.toString('base64')}`)
    expect(calls).to.deep.equal([{ url: LOGO, maxBytes: 256 * 1024 }])
  })

  it('drops an SVG or any non-image body, whatever the URL says', async () => {
    serve(SVG)
    expect(await clientLogoDataUri('https://evil.example.com/logo.png')).to.be.undefined
  })

  it('has no logo when there is none, it is not https, or it is not a URL', async () => {
    serve(PNG)
    expect(await clientLogoDataUri(undefined)).to.be.undefined
    expect(await clientLogoDataUri('')).to.be.undefined
    expect(await clientLogoDataUri('http://client.example.com/logo.png')).to.be.undefined
    expect(await clientLogoDataUri('not a url')).to.be.undefined
    expect(calls).to.be.empty
  })

  it('never throws when the fetch fails, so the page shows its generic icon', async () => {
    serve(new Error('client.example.com resolves to a non-public address'))
    expect(await clientLogoDataUri('https://client.example.com/logo.png')).to.be.undefined
  })

  it('fetches a logo once for many consent pages', async () => {
    serve(PNG)
    const [a, b] = await Promise.all([clientLogoDataUri(LOGO), clientLogoDataUri(LOGO)])
    const c = await clientLogoDataUri(LOGO)
    expect(a).to.equal(b).and.to.equal(c)
    expect(calls).to.have.length(1)
  })

  it('remembers a failure too, without fetching it on every page', async () => {
    serve(new Error('HTTP 503'))
    await clientLogoDataUri(LOGO)
    await clientLogoDataUri(LOGO)
    expect(calls).to.have.length(1)
  })
})
