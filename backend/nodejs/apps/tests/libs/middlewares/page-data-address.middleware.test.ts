// The data file of a page, opened as a page: end to end over a socket, as app.ts mounts it.
import 'reflect-metadata'
import { once } from 'events'
import fs from 'fs'
import http from 'http'
import { AddressInfo } from 'net'
import os from 'os'
import path from 'path'
import express from 'express'
import { expect } from 'chai'
import { pageForItsDataAddress } from '../../../src/libs/middlewares/page-data-address.middleware'

/** What browsers send to open a page, and what the router's fetch sends. */
const OPENS = 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
const FETCHES = '*/*'

describe('pageForItsDataAddress', () => {
  let dir: string
  let server: http.Server

  const get = (url: string, accept?: string, method = 'GET'): Promise<{ status: number; headers: http.IncomingHttpHeaders; body: string }> =>
    new Promise((resolve, reject) => {
      const { port } = server.address() as AddressInfo
      http
        .request({ host: '127.0.0.1', port, path: url, method, headers: accept === undefined ? {} : { Accept: accept } }, (res) => {
          let body = ''
          res.on('data', (part: Buffer) => (body += part.toString()))
          res.on('end', () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body }))
        })
        .on('error', reject)
        .end()
    })

  before(async () => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'page-data-'))
    for (const page of ['', 'login']) {
      fs.mkdirSync(path.join(dir, page), { recursive: true })
      fs.writeFileSync(path.join(dir, page, 'index.html'), `<p>${page || 'root'}</p>`)
      fs.writeFileSync(path.join(dir, page, 'index.txt'), '1:"$Sreact.fragment"')
    }
    fs.writeFileSync(path.join(dir, 'notes.txt'), 'notes')
    const app = express()
    app.use(pageForItsDataAddress())
    app.use(express.static(dir))
    server = app.listen(0, '127.0.0.1')
    await once(server, 'listening')
  })

  after(() => {
    server.close()
    fs.rmSync(dir, { recursive: true, force: true })
  })

  for (const [opened, shown, page] of [
    ['/login/index.txt', '/login/', 'login'],
    ['/index.txt', '/', 'root'],
    ['/login/index.txt?returnTo=%2Fchat%2F%3Fa%3D1&b=2', '/login/?returnTo=%2Fchat%2F%3Fa%3D1&b=2', 'login'],
  ] as const) {
    it(`${opened} opened as a page leads to ${shown}`, async () => {
      const answer = await get(opened, OPENS)
      expect(answer.status).to.equal(302)
      const next = new URL(answer.headers.location ?? '', `http://app.test${opened}`)
      expect(next.origin + next.pathname + next.search).to.equal(`http://app.test${shown}`)
      expect((await get(next.pathname + next.search, OPENS)).body).to.equal(`<p>${page}</p>`)
    })
  }

  it("the router's own request still gets the file, and caches keep the two apart", async () => {
    for (const accept of [FETCHES, undefined]) {
      const answer = await get('/login/index.txt?_rsc=1a2b', accept)
      expect(answer.status).to.equal(200)
      expect(answer.body).to.equal('1:"$Sreact.fragment"')
      expect(answer.headers.vary).to.equal('Accept')
    }
  })

  it('is kept by no cache', async () => {
    expect((await get('/login/index.txt', OPENS)).headers['cache-control']).to.equal('no-store')
    expect((await get('/login/index.txt', FETCHES)).headers['cache-control']).to.equal('public, max-age=0')
  })

  it('leaves an API address to the API', async () => {
    for (const address of ['/api/v1/document/index.txt', '/mcp/index.txt', '/.well-known/index.txt']) {
      const answer = await get(address, OPENS)
      expect(answer.status, address).to.equal(404)
      expect(answer.headers.vary, address).to.equal(undefined)
    }
  })

  it('answers GET and HEAD only', async () => {
    expect((await get('/login/index.txt', OPENS, 'HEAD')).status).to.equal(302)
    for (const method of ['POST', 'PUT', 'DELETE']) expect((await get('/login/index.txt', OPENS, method)).status, method).to.equal(404)
  })

  it('never leads to another site', async () => {
    for (const opened of ['//elsewhere.test/index.txt', '/\\elsewhere.test/index.txt', '///elsewhere.test/index.txt?x=//elsewhere.test']) {
      const { status, headers } = await get(opened, OPENS)
      expect(status, opened).to.equal(302)
      expect(new URL(headers.location ?? '', `http://app.test${opened.replace(/^[/\\]+/, '/')}`).origin, opened).to.equal('http://app.test')
      expect(headers.location, opened).to.match(/^\.\/(\?|$)/)
    }
  })

  it('leaves every other address alone', async () => {
    expect((await get('/notes.txt', OPENS)).body).to.equal('notes')
    expect((await get('/login/', OPENS)).body).to.equal('<p>login</p>')
    expect((await get('/login/index.txt/', OPENS)).status).to.equal(404)
  })
})
