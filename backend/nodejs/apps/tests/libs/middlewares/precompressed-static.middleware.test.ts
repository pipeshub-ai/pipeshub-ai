// Compressed build assets, end to end over a socket: real express and express.static on a temporary folder.
import 'reflect-metadata'
import { once } from 'events'
import fs from 'fs'
import http from 'http'
import { AddressInfo } from 'net'
import os from 'os'
import path from 'path'
import zlib from 'zlib'
import express from 'express'
import { expect } from 'chai'
import { precompressedStatic } from '../../../src/libs/middlewares/precompressed-static.middleware'

const SCRIPT = 'console.log("chunk");'.repeat(50)
const CHUNK = '/_next/static/chunks/app/(main)/page-1a2b.js'

describe('precompressedStatic', () => {
  let dir: string
  let server: http.Server

  /** http.get, not fetch: fetch always offers its own encodings and unpacks the answer. */
  const get = (url: string, acceptEncoding?: string): Promise<{ status: number; headers: http.IncomingHttpHeaders; body: Buffer }> =>
    new Promise((resolve, reject) => {
      const { port } = server.address() as AddressInfo
      const headers = acceptEncoding === undefined ? {} : { 'Accept-Encoding': acceptEncoding }
      http
        .get({ host: '127.0.0.1', port, path: url, headers }, (res) => {
          const parts: Buffer[] = []
          res.on('data', (part: Buffer) => parts.push(part))
          res.on('end', () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body: Buffer.concat(parts) }))
        })
        .on('error', reject)
    })

  before(async () => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'static-'))
    const chunk = path.join(dir, CHUNK)
    fs.mkdirSync(path.dirname(chunk), { recursive: true })
    fs.writeFileSync(chunk, SCRIPT)
    fs.writeFileSync(`${chunk}.br`, zlib.brotliCompressSync(SCRIPT))
    fs.writeFileSync(`${chunk}.gz`, zlib.gzipSync(SCRIPT))
    fs.writeFileSync(path.join(dir, '_next/static/plain.js'), SCRIPT)
    fs.writeFileSync(path.join(dir, 'index.html'), '<p>shell</p>')
    const app = express()
    app.use(precompressedStatic(dir))
    app.use(express.static(dir))
    server = app.listen(0, '127.0.0.1')
    await once(server, 'listening')
  })

  after(() => {
    server.close()
    fs.rmSync(dir, { recursive: true, force: true })
  })

  it('sends brotli when the browser takes it, and says so to caches', async () => {
    const answer = await get(`${CHUNK}?v=1`, 'gzip, deflate, br, zstd')
    expect(answer.status).to.equal(200)
    expect(answer.headers['content-encoding']).to.equal('br')
    expect(answer.headers['content-type']).to.equal('application/javascript; charset=UTF-8')
    expect(answer.headers.vary).to.equal('Accept-Encoding')
    expect(zlib.brotliDecompressSync(answer.body).toString()).to.equal(SCRIPT)
  })

  it('finds a chunk whose address is percent-encoded, and sends gzip when brotli is not offered', async () => {
    const answer = await get('/_next/static/chunks/app/%28main%29/page-1a2b.js', 'gzip')
    expect(answer.headers['content-encoding']).to.equal('gzip')
    expect(zlib.gunzipSync(answer.body).toString()).to.equal(SCRIPT)
  })

  it('sends the plain file to a client that takes no encoding, still marked as varying', async () => {
    for (const accept of [undefined, 'identity', 'br;q=0, gzip;q=0']) {
      const answer = await get(CHUNK, accept)
      expect(answer.headers['content-encoding'], String(accept)).to.equal(undefined)
      expect(answer.headers.vary).to.equal('Accept-Encoding')
      expect(answer.body.toString()).to.equal(SCRIPT)
    }
  })

  it('leaves a file without a compressed copy, a page and a missing file alone', async () => {
    const plain = await get('/_next/static/plain.js', 'br')
    expect(plain.headers['content-encoding']).to.equal(undefined)
    expect(plain.body.toString()).to.equal(SCRIPT)
    expect((await get('/', 'br')).headers['content-encoding']).to.equal(undefined)
    expect((await get('/_next/static/gone.js', 'br')).status).to.equal(404)
    expect((await get('/_next/static/%E0%A4%A.js', 'br')).status).to.equal(404)
  })

  it('does nothing when the web app was not built into the server', () => {
    expect(() => precompressedStatic(path.join(dir, 'missing'))).to.not.throw()
  })
})
