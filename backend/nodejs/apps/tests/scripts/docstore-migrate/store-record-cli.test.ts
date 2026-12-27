/**
 * The documented move and its rollback, through the tool's command line, with the start that follows each. The copy itself is
 * stubbed: the real moves are covered by the *.itest.ts files beside this one.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import fs from 'fs'
import os from 'os'
import path from 'path'
import { checkStores, recordStores } from '../../../src/libs/config/store-record'
import { runCli } from '../../../src/scripts/docstore-migrate/cli'
import * as offline from '../../../src/scripts/docstore-migrate/offline'
import * as online from '../../../src/scripts/docstore-migrate/online'
import * as reverse from '../../../src/scripts/docstore-migrate/reverse'
import * as reverseFollow from '../../../src/scripts/docstore-migrate/reverse-follow'
import { MigrationRuntime } from '../../../src/scripts/docstore-migrate/runtime'

describe('the store record follows a move of the documents', () => {
  let dir: string
  const env = (docStore: string): NodeJS.ProcessEnv => ({
    PIPESHUB_DATA_DIR: dir,
    DOC_STORE: docStore,
    MONGO_URI: 'mongodb://localhost:1/unused',
    MONGO_DB_NAME: 'unused',
  })
  const starts = (docStore: string): boolean => checkStores(env(docStore)).refusal === undefined
  const run = async (argv: string[]): Promise<number> => {
    const write = process.stdout.write
    process.stdout.write = (() => true) as typeof process.stdout.write
    try {
      return await runCli(argv, env('mongo'))
    } finally {
      process.stdout.write = write
    }
  }

  beforeEach(async () => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stores-cli-'))
    sinon.stub(MigrationRuntime, 'open').resolves({ close: async () => undefined } as never)
    await recordStores(env('mongo'), async () => true)
  })
  afterEach(() => {
    sinon.restore()
    fs.rmSync(dir, { recursive: true, force: true })
  })

  it('offline move, start, rollback, start', async () => {
    sinon.stub(offline, 'migrateOffline').resolves({ ok: true } as never)
    sinon.stub(reverse, 'rollback').resolves({ ok: true } as never)
    expect(await run(['migrate', '--offline'])).to.equal(0)
    expect(starts('postgres')).to.equal(true)
    expect(starts('mongo')).to.equal(false)
    expect(await run(['rollback'])).to.equal(0)
    expect(starts('mongo')).to.equal(true)
    expect(starts('postgres')).to.equal(false)
  })

  it('cut-over, start, online rollback, start', async () => {
    sinon.stub(online, 'cutover').resolves({ ok: true, stage: 'done', message: '', steps: [] })
    sinon.stub(reverseFollow, 'rollbackOnline').resolves({ ok: true } as never)
    expect(await run(['cutover'])).to.equal(0)
    expect(starts('postgres')).to.equal(true)
    expect(await run(['rollback', '--online'])).to.equal(0)
    expect(starts('shadow')).to.equal(true)
  })

  it('a failed rollback changes nothing', async () => {
    sinon.stub(offline, 'migrateOffline').resolves({ ok: true } as never)
    sinon.stub(reverse, 'rollback').resolves({ ok: false } as never)
    await run(['migrate', '--offline'])
    expect(await run(['rollback'])).to.equal(1)
    expect(starts('postgres')).to.equal(true)
    expect(starts('mongo')).to.equal(false)
  })

  it('a move leaves a record that names an unknown store, and does not promise a code', async () => {
    const later = 'format=1\ndocuments=mongo\nvectors=milvus\nchanges=2\n'
    fs.writeFileSync(path.join(dir, 'stores.record'), later)
    sinon.stub(offline, 'migrateOffline').resolves({ ok: true } as never)
    const stderr = sinon.stub(process.stderr, 'write').returns(true)
    const code = await run(['migrate', '--offline'])
    const said = stderr.getCalls().map((c) => String(c.args[0])).join('')
    stderr.restore()
    expect(code).to.equal(0)
    expect(fs.readFileSync(path.join(dir, 'stores.record'), 'utf8')).to.equal(later)
    expect(said).to.contain('vectors=milvus').and.not.contain('code to set')
  })

  it('a move whose record cannot be written says the data moved and not to move it again', async function () {
    if (process.getuid?.() === 0) this.skip()
    sinon.stub(offline, 'migrateOffline').resolves({ ok: true } as never)
    const stderr = sinon.stub(process.stderr, 'write').returns(true)
    fs.chmodSync(dir, 0o555)
    const code = await run(['migrate', '--offline'])
    fs.chmodSync(dir, 0o755)
    const said = stderr.getCalls().map((c) => String(c.args[0])).join('')
    stderr.restore()
    expect(code).to.equal(0)
    expect(said).to.contain('The data has moved').and.contain('Do not run the move again')
  })

  it('a dry run or a refused move changes nothing', async () => {
    sinon.stub(offline, 'migrateOffline').resolves({ ok: true } as never)
    sinon.stub(online, 'cutover').resolves({ ok: false, stage: 'F0', message: '', steps: [] })
    await run(['migrate', '--offline', '--dry-run'])
    await run(['cutover'])
    expect(starts('mongo')).to.equal(true)
    expect(starts('postgres')).to.equal(false)
  })
})
