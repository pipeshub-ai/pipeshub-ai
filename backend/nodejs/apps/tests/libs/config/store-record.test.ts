import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { randomBytes } from 'crypto'
import fs from 'fs'
import os from 'os'
import path from 'path'
import {
  KINDS,
  RECORD_FILE,
  checkStores,
  configuredStores,
  moveCode,
  readRecord,
  recordEtcdCopy,
  recordStores,
  etcdCopy,
  etcdCopiedEarlier,
} from '../../../src/libs/config/store-record'
import { loadConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config'

let dir: string
const base = (extra: NodeJS.ProcessEnv = {}): NodeJS.ProcessEnv => ({
  PIPESHUB_DATA_DIR: dir,
  DOC_STORE: 'mongo',
  DATA_STORE: 'neo4j',
  VECTOR_DB_TYPE: 'qdrant',
  KV_STORE_TYPE: 'redis',
  ...extra,
})
const file = () => path.join(dir, RECORD_FILE)
const text = () => fs.readFileSync(file(), 'utf8')
const yes = async () => true
const no = async () => false
const codeOf = (env: NodeJS.ProcessEnv): string =>
  /PIPESHUB_STORES_CHANGE=(move-[0-9a-f]{10})/.exec(checkStores(env).refusal ?? '')![1]!

describe('store record', () => {
  beforeEach(() => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stores-'))
  })
  afterEach(() => {
    fs.chmodSync(dir, 0o755)
    fs.rmSync(dir, { recursive: true, force: true })
  })

  it('writes nothing while the document store has no organisation', async () => {
    await recordStores(base(), no)
    expect(fs.existsSync(file())).to.equal(false)
    await recordStores(base(), yes)
    expect(text()).to.equal('format=1\ndocuments=mongo\ngraph=neo4j\nvectors=qdrant\nkey-value=redis\n')
  })

  it('refuses on a recorded difference without opening a store', async () => {
    await recordStores(base(), yes)
    expect(checkStores(base())).to.deep.equal({})
    const { refusal } = checkStores(base({ DATA_STORE: 'arangodb' }))
    expect(refusal).to.contain('mongodb-neo4j-qdrant-redis')
    expect(refusal).to.contain('mongodb-arangodb-qdrant-redis')
    expect(refusal).to.contain('DATA_STORE')
    // an unset setting is its code default
    expect(checkStores(base({ DATA_STORE: undefined })).refusal).to.be.a('string')
  })

  it('records shadow as mongo', async () => {
    await recordStores(base({ DOC_STORE: 'shadow' }), yes)
    expect(text()).to.contain('documents=mongo\n')
    expect(checkStores(base({ DOC_STORE: 'mongo' }))).to.deep.equal({})
  })

  it('reads the settings as the services do', () => {
    expect(configuredStores({})).to.deep.equal({ documents: 'mongo', graph: 'arangodb', vectors: 'qdrant', 'key-value': 'redis' })
    expect(configuredStores({ PIPESHUB_STORE: 'postgres' })['key-value']).to.equal('postgres')
    expect(configuredStores({ KV_STORE_TYPE: 'etcd3' })['key-value']).to.equal('etcd')
    expect(configuredStores({ VECTOR_DB_TYPE: ' PgVector ' }).vectors).to.equal('pgvector')
  })

  it('resolves every setting as the services do', () => {
    const { resolution } = JSON.parse(
      fs.readFileSync(path.join(__dirname, '../../../../../../contracts/deployment/store-settings.json'), 'utf8'),
    ) as { resolution: Record<string, [string | null, string | null][] | string> }
    for (const [kind, { setting, names }] of Object.entries(KINDS)) {
      const cases = resolution[setting] as [string | null, string | null][]
      expect(cases, setting).to.be.an('array')
      for (const [value, store] of cases) {
        const got = configuredStores(value === null ? {} : { [setting]: value })[kind as keyof typeof KINDS]
        const said = `${setting}=${JSON.stringify(value)}`
        // a value the service refuses must not pass for a store
        if (store === null) expect(names, said).to.not.include(got)
        else expect(got, said).to.equal(store)
      }
    }
  })

  it('reads KV_STORE_TYPE as the Node services do', () => {
    const before = process.env.KV_STORE_TYPE
    const secret = process.env.SECRET_KEY
    process.env.SECRET_KEY ||= randomBytes(32).toString('hex')
    for (const value of ['', 'redis ', 'Postgres', 'etcd3', 'REDIS']) {
      process.env.KV_STORE_TYPE = value
      expect(loadConfigurationManagerConfig().storeType, value).to.equal(
        { redis: 'redis', postgres: 'postgres', etcd: 'etcd3' }[configuredStores({ KV_STORE_TYPE: value })['key-value'] as 'redis'],
      )
    }
    if (before === undefined) delete process.env.KV_STORE_TYPE
    else process.env.KV_STORE_TYPE = before
    if (secret === undefined) delete process.env.SECRET_KEY
  })

  it('names the settings and defaults of the shared contract', () => {
    const contract = JSON.parse(
      fs.readFileSync(path.join(__dirname, '../../../../../../contracts/deployment/store-settings.json'), 'utf8'),
    ) as { stated: Record<string, { readers: { code: string }[] }> }
    const defaults = configuredStores({})
    for (const [kind, { setting, names }] of Object.entries(KINDS)) {
      const code = contract.stated[setting]!.readers[0]!.code
      expect(defaults[kind as keyof typeof KINDS], setting).to.equal(code.toLowerCase())
      expect(names, setting).to.include(code.toLowerCase())
    }
  })

  describe('accepting a move', () => {
    const moved = () => base({ DATA_STORE: 'postgres' })
    beforeEach(async () => {
      await recordStores(base(), yes)
    })

    it('accepts only the code of this move', async () => {
      const env = { ...moved(), PIPESHUB_STORES_CHANGE: codeOf(moved()) }
      expect(checkStores(env)).to.deep.equal({})
      expect(checkStores({ ...env, DATA_STORE: 'arangodb' }).refusal).to.be.a('string')
      expect(checkStores({ ...env, VECTOR_DB_TYPE: 'redis' }).refusal).to.be.a('string')
      await recordStores(env, yes)
      expect(text()).to.contain('graph=postgres\n')
      expect(checkStores(moved())).to.deep.equal({})
    })

    it('never accepts allow', () => {
      for (const value of ['allow', 'true', '1', 'yes', ''])
        expect(checkStores({ ...moved(), PIPESHUB_STORES_CHANGE: value }).refusal, value).to.be.a('string')
    })

    it('a stale code does nothing once the record matches, and does not accept the way back', async () => {
      const code = codeOf(moved())
      await recordStores({ ...moved(), PIPESHUB_STORES_CHANGE: code }, yes)
      expect(checkStores({ ...moved(), PIPESHUB_STORES_CHANGE: code })).to.deep.equal({})
      expect(checkStores(base({ PIPESHUB_STORES_CHANGE: code })).refusal).to.be.a('string')
    })

    it('a start that was not checked does not change a recorded value', async () => {
      await recordStores(moved(), yes)
      expect(text()).to.contain('graph=neo4j\n')
    })

    it('allows the etcd to Redis copy the application makes itself', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n')
      expect(checkStores(base()).refusal).to.be.a('string')
      const env = base({ ETCD_URL: 'http://etcd:2379' })
      expect(checkStores(env)).to.deep.equal({})
      // a set ETCD_URL is not proof that anything was copied
      await recordStores(env, yes)
      expect(text()).to.contain('key-value=etcd\n')
      recordEtcdCopy(env)
      expect(text()).to.contain('key-value=redis\n')
    })

    it('a code is good for one move', async () => {
      const code = codeOf(moved())
      await recordStores({ ...moved(), PIPESHUB_STORES_CHANGE: code }, yes)
      await recordStores(base({ PIPESHUB_STORES_CHANGE: codeOf(base()) }), yes)
      expect(text()).to.contain('graph=neo4j\n')
      expect(checkStores({ ...moved(), PIPESHUB_STORES_CHANGE: code }).refusal).to.be.a('string')
    })
  })

  it('names every move, and says nothing was copied from etcd', async () => {
    fs.writeFileSync(file(), 'format=1\ngraph=neo4j\nkey-value=etcd\n')
    const env = base({ DATA_STORE: 'arangodb', ETCD_URL: 'http://etcd:2379' })
    const { refusal } = checkStores(env)
    expect(refusal).to.contain('DATA_STORE')
    expect(refusal).to.contain('KV_STORE_TYPE')
    expect(refusal).to.contain('Nothing has been copied from etcd')
    expect(refusal).to.contain('without the etcd settings')
    expect(checkStores(base({ DATA_STORE: 'arangodb', KV_STORE_TYPE: 'etcd' })).refusal).to.not.contain('copied from etcd')
  })

  describe('a record it cannot rely on', () => {
    it('learns a missing field', async () => {
      fs.writeFileSync(file(), 'format=1\ngraph=neo4j\n')
      expect(checkStores(base({ VECTOR_DB_TYPE: 'redis' }))).to.deep.equal({})
      await recordStores(base({ VECTOR_DB_TYPE: 'redis' }), yes)
      expect(text()).to.contain('vectors=redis\n')
    })

    for (const [name, damaged] of [
      ['a value cut short', 'format=1\ndocuments=mongo\ngraph=ne'],
      ['an empty value', 'format=1\ngraph=\n'],
      ['zeros in a value', 'format=1\ngraph=neo4j\0\0\n'],
      ['a last line cut before its end', 'format=1\ngraph=arangodb'],
    ] as const)
      it(`warns and starts on ${name}`, () => {
        fs.writeFileSync(file(), damaged)
        const result = checkStores(base())
        expect(result.refusal).to.equal(undefined)
        expect(result.warning).to.contain('cannot be read')
      })

    it('never writes a name the application does not know', async () => {
      await recordStores(base({ DATA_STORE: 'neo5j' }), yes)
      expect(text()).to.not.contain('graph=')
    })

    it('flushes before the rename, under a name of its own each time', async () => {
      const sync = sinon.spy(fs, 'fsyncSync')
      const rename = sinon.spy(fs, 'renameSync')
      await recordStores(base(), yes)
      fs.rmSync(file())
      await recordStores(base(), yes)
      expect(sync.calledBefore(rename)).to.equal(true)
      const [first, second] = rename.getCalls().map((c) => String(c.args[0]))
      expect(first).to.contain(os.hostname()).and.not.equal(second)
      sinon.restore()
    })

    it('flushes the directory after the rename, so the new name survives a crash', async () => {
      const sync = sinon.spy(fs, 'fsyncSync')
      const open = sinon.spy(fs, 'openSync')
      const rename = sinon.spy(fs, 'renameSync')
      await recordStores(base(), yes)
      expect(open.getCalls().some((c) => c.args[0] === dir)).to.equal(true)
      expect(sync.lastCall.calledAfter(rename.firstCall)).to.equal(true)
      sinon.restore()
    })

    it('keeps unknown keys', async () => {
      fs.writeFileSync(file(), 'format=1\nlater=thing\n')
      await recordStores(base(), yes)
      expect(text()).to.contain('later=thing\n')
      expect(checkStores(base())).to.deep.equal({})
    })

    it('starts on an unreadable record', async () => {
      fs.writeFileSync(file(), 'graph=arangodb\n')
      const result = checkStores(base())
      expect(result.refusal).to.equal(undefined)
      expect(result.warning).to.contain('cannot be read')
      fs.rmSync(file())
      fs.mkdirSync(file())
      expect(checkStores(base()).warning).to.contain('cannot be read')
      expect(await recordStores(base(), yes)).to.contain('left as it is')
    })

    it('leaves an unreadable record untouched and says how to repair it', async () => {
      const damaged = 'format=1\ndocuments=mongo\ngraph=ne'
      fs.writeFileSync(file(), damaged)
      // a start that also lost a setting must not record what it fell back to
      const warning = await recordStores(base({ DATA_STORE: 'arangodb' }), yes)
      expect(text()).to.equal(damaged)
      expect(warning).to.contain('left as it is').and.contain('delete the file')
      expect(checkStores(base()).warning).to.contain('delete the file')
    })

    for (const [name, record, expected] of [
      ['a later store, key-value redis', 'format=1\nvectors=milvus\nkey-value=redis\n', 'never'],
      ['a later key-value store', 'format=1\nkey-value=valkey\n', 'never'],
      ['a later format', 'format=2\nkey-value=redis\n', 'never'],
      ['a later store, key-value etcd', 'format=1\nvectors=milvus\nkey-value=etcd\n', 'allowed'],
    ] as const)
      it(`allows an etcd copy on ${name}: ${expected}`, () => {
        fs.writeFileSync(file(), record)
        expect(etcdCopy(base())).to.equal(expected)
        expect(text()).to.equal(record)
      })

    it('never tells the operator to delete the completed flag', () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n')
      const { message } = etcdCopiedEarlier(base(), 'pipeshub:kv:')
      expect(message).to.not.match(/delete/i)
      expect(message).to.contain('KV_STORE_TYPE=etcd').and.contain('PIPESHUB_STORES_CHANGE=move-')
    })

    it('leaves a newer format untouched', async () => {
      const newer = 'format=2\ngraph=arangodb\n'
      fs.writeFileSync(file(), newer)
      const result = checkStores(base())
      expect(result.refusal).to.equal(undefined)
      expect(result.warning).to.contain('newer release')
      await recordStores(base(), yes)
      expect(text()).to.equal(newer)
    })

    // what a later release writes, read after a rollback: rewritten, it would lose its count and let a used code work again
    it('leaves a record that names an unknown store untouched', async () => {
      const later = 'format=1\ndocuments=mongo\ngraph=neo4j\nvectors=milvus\nkey-value=redis\nchanges=2\n'
      fs.writeFileSync(file(), later)
      const result = checkStores(base())
      expect(result.refusal).to.equal(undefined)
      expect(result.warning).to.contain('vectors=milvus').and.contain('left as it is')
      expect(await recordStores(base(), yes)).to.equal(undefined)
      recordEtcdCopy(base())
      expect(text()).to.equal(later)
    })

    it('starts when the volume cannot be written', async function () {
      if (process.getuid?.() === 0) this.skip()
      fs.chmodSync(dir, 0o555)
      expect(await recordStores(base(), yes)).to.contain('could not be written')
      expect(checkStores(base())).to.deep.equal({})
    })

    it('writes by rename, leaving no temporary file', async () => {
      await recordStores(base(), yes)
      const inode = fs.statSync(file()).ino
      fs.writeFileSync(file(), 'format=1\n')
      await recordStores(base(), yes)
      expect(fs.statSync(file()).ino).to.not.equal(inode)
      expect(fs.readdirSync(dir)).to.deep.equal([RECORD_FILE])
    })

    it('does nothing without a data directory or an answer from the store', async () => {
      await recordStores(base({ PIPESHUB_DATA_DIR: path.join(dir, 'absent') }), yes)
      expect(fs.readdirSync(dir)).to.deep.equal([])
      const warning = await recordStores(base(), async () => {
        throw new Error('down')
      })
      expect(warning).to.contain('down')
      expect(readRecord(file()).state).to.equal('none')
    })
  })

  it('gives one code per move', () => {
    const fields = new Map([['graph', 'neo4j']])
    const now = configuredStores(base({ DATA_STORE: 'postgres' }))
    expect(moveCode(fields, now)).to.equal(moveCode(new Map(fields), now))
    expect(moveCode(fields, now)).to.not.equal(moveCode(new Map([['graph', 'arangodb']]), now))
  })
})
