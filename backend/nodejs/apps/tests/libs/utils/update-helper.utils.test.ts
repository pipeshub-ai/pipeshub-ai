import { expect } from 'chai'
import { promises as fs } from 'fs'
import os from 'os'
import path from 'path'
import { oneClickUpgrade, parseReport, requestUpgrade } from '../../../src/libs/utils/update-helper.utils'

describe('update-helper.utils', () => {
  let dir: string
  const now = Date.parse('2026-12-20T12:00:00Z')

  beforeEach(async () => {
    dir = await fs.mkdtemp(path.join(os.tmpdir(), 'updates-'))
    await fs.mkdir(path.join(dir, 'inbox'))
    await fs.mkdir(path.join(dir, 'outbox'))
  })
  afterEach(async () => {
    await fs.rm(dir, { recursive: true, force: true })
  })

  const outbox = (name: string, body: string) => fs.writeFile(path.join(dir, 'outbox', name), body)

  it('offers nothing until the host helper has set itself up', async () => {
    expect(await oneClickUpgrade(dir, now)).to.deep.equal({ available: false, requested: false, report: null })
    await outbox('helper.json', '{"protocol":2}')
    expect((await oneClickUpgrade(dir, now)).available).to.equal(false)
    await outbox('helper.json', '{"protocol":1}')
    expect((await oneClickUpgrade(dir, now)).available).to.equal(true)
  })

  it('reads the helper report, keeping only fields of the expected shape', async () => {
    await outbox(
      'status.json',
      '{"state":"failed","version":"1.4.0","reason":"upgrade-failed","updatedAt":"2026-12-20T11:00:00Z","extra":"x"}',
    )
    expect((await oneClickUpgrade(dir, now)).report).to.deep.equal({
      state: 'failed',
      version: '1.4.0',
      reason: 'upgrade-failed',
      updatedAt: '2026-12-20T11:00:00.000Z',
    })
    expect(parseReport({ state: 'done', updatedAt: '2026-12-20T11:00:00Z' }, now)).to.equal(null)
    expect(parseReport({ state: 'failed', updatedAt: 'soon' }, now)).to.equal(null)
    expect(
      parseReport({ state: 'refused', version: '<b>', reason: 'Not A Code!', updatedAt: '2026-12-20T11:00:00Z' }, now),
    ).to.include({ version: '', reason: '' })
    await outbox('status.json', 'not json')
    expect((await oneClickUpgrade(dir, now)).report).to.equal(null)
  })

  it('reads a run whose heartbeat stopped for 15 minutes as failed, however long it has run', () => {
    const report = parseReport({ state: 'running', version: '1.4.0', reason: '', updatedAt: '2026-12-20T11:44:00Z' }, now)
    expect(report).to.include({ state: 'failed', reason: 'stopped-reporting' })
    expect(parseReport({ state: 'running', version: '1.4.0', reason: '', updatedAt: '2026-12-20T11:50:00Z' }, now))
      .to.include({ state: 'running' })
  })

  it('leaves exactly one request, holding only the release', async () => {
    await requestUpgrade('1.4.0', dir)
    expect(await fs.readFile(path.join(dir, 'inbox', 'request'), 'utf8')).to.equal('1.4.0\n')
    expect(await fs.readdir(path.join(dir, 'inbox'))).to.deep.equal(['request'])
    expect((await oneClickUpgrade(dir, now)).requested).to.equal(true)
    await requestUpgrade('1.4.0', dir).then(
      () => expect.fail('a second request while one waits'),
      (e: NodeJS.ErrnoException) => expect(e.code).to.equal('EEXIST'),
    )
  })

  it('never writes anything but a release number', async () => {
    for (const v of ['1.4.0; rm -rf /', 'v1.4.0', '1.4', '../1.4.0']) {
      await requestUpgrade(v, dir).then(
        () => expect.fail(`accepted ${v}`),
        (e: Error) => expect(e.message).to.contain('not a release'),
      )
    }
    expect(await fs.readdir(path.join(dir, 'inbox'))).to.deep.equal([])
  })
})
