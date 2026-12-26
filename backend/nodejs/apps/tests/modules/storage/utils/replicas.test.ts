import { expect } from 'chai'
import sinon from 'sinon'
import {
  appReplicaCeiling,
  configuredLocalStorageReplicaProblem,
  localStorageReplicaProblem,
  setStorageReplicaProblemReader,
  storageReplicaProblem,
} from '../../../../src/modules/storage/utils/replicas'

describe('storage/utils/replicas', () => {
  it('reads the replica ceiling the Helm chart sets', () => {
    expect(appReplicaCeiling({ PIPESHUB_APP_MAX_REPLICAS: '6' })).to.equal(6)
  })

  for (const value of [undefined, '', '1', '0', '-3', 'abc']) {
    it(`treats ${JSON.stringify(value)} as a single replica (Compose, dev)`, () => {
      const env = value === undefined ? {} : { PIPESHUB_APP_MAX_REPLICAS: value }
      expect(appReplicaCeiling(env)).to.equal(1)
      expect(localStorageReplicaProblem(env)).to.equal(null)
    })
  }

  it('explains the problem with more than one replica', () => {
    const problem = localStorageReplicaProblem({ PIPESHUB_APP_MAX_REPLICAS: '2' })
    expect(problem).to.contain('up to 2 app replicas')
    expect(problem).to.contain('S3, Azure Blob or Google Cloud Storage')
  })

  for (const [what, stored] of [
    ['one layer', JSON.stringify({ storageType: 's3' })],
    ['a JSON string of JSON (older Python writer)', JSON.stringify(JSON.stringify({ storageType: 's3' }))],
  ] as const) {
    it(`reads the saved storage type stored as ${what}`, async () => {
      const kv = { get: async () => stored } as never
      expect(await configuredLocalStorageReplicaProblem(kv, { PIPESHUB_APP_MAX_REPLICAS: '2' })).to.equal(null)
    })
  }

  describe('the default reader: the one /services/storage key', () => {
    const SEVERAL = { PIPESHUB_APP_MAX_REPLICAS: '2' }
    const store = (stored: unknown) => {
      const get = sinon.stub().resolves(stored)
      return { kv: { get } as never, get }
    }

    for (const [what, stored] of [
      ['no saved setting', null],
      ['an empty one', ''],
      ['one that names no storage type', '{}'],
      ['local storage', JSON.stringify({ storageType: 'local' })],
    ] as const) {
      it(`warns for ${what} (local storage)`, async () => {
        const { kv, get } = store(stored)
        expect(await configuredLocalStorageReplicaProblem(kv, SEVERAL)).to.equal(localStorageReplicaProblem(SEVERAL))
        expect(get.calledOnceWithExactly('/services/storage')).to.equal(true)
      })
    }

    for (const type of ['s3', 'azureBlob']) {
      it(`does not warn for ${type}`, async () => {
        expect(await configuredLocalStorageReplicaProblem(store(JSON.stringify({ storageType: type })).kv, SEVERAL)).to.equal(null)
      })
    }

    it('reads nothing with a single replica', async () => {
      const { kv, get } = store(null)
      expect(await configuredLocalStorageReplicaProblem(kv, {})).to.equal(null)
      expect(get.called).to.equal(false)
    })

    it('throws on a setting that is not JSON, rather than read it as local', async () => {
      let error: unknown
      try {
        await configuredLocalStorageReplicaProblem(store('not json').kv, SEVERAL)
      } catch (e) {
        error = e
      }
      expect((error as Error).message).to.equal('The saved storage setting is not valid JSON')
    })

    it('never puts the stored text in the error: it can hold storage credentials', async () => {
      const secret = 'AKIAFAKEKEY0000SECRET'
      let error: unknown
      try {
        await configuredLocalStorageReplicaProblem(store(`{"s3":{"accessKey":"${secret}" oops`).kv, SEVERAL)
      } catch (e) {
        error = e
      }
      expect(`${(error as Error).message} ${(error as Error).stack}`).not.to.contain(secret)
    })
  })

  describe('storageReplicaProblem: the check the /health warning and the start-up log use', () => {
    afterEach(() => setStorageReplicaProblemReader())

    it('reads through the default reader unless a boot hook replaces it', async () => {
      const kv = { get: sinon.stub().resolves(null) } as never
      expect(await storageReplicaProblem(kv, { PIPESHUB_APP_MAX_REPLICAS: '3' })).to.contain('up to 3 app replicas')
    })

    it('answers with the reader a boot hook sets, and the default again once it is restored', async () => {
      const kv = { get: sinon.stub().resolves(null) } as never
      const env = { PIPESHUB_APP_MAX_REPLICAS: '3' }
      const reader = sinon.stub().resolves(null)
      setStorageReplicaProblemReader(reader)
      expect(await storageReplicaProblem(kv, env)).to.equal(null)
      expect(reader.calledOnceWithExactly(kv, env, { scope: 'install' })).to.equal(true)
      setStorageReplicaProblemReader()
      expect(await storageReplicaProblem(kv, env)).to.contain('up to 3 app replicas')
    })

    it('rejects, rather than throws at the call, when a replacement reader throws before it returns a promise', async () => {
      setStorageReplicaProblemReader(() => {
        throw new Error('the reader failed')
      })
      let answer: Promise<string | null> | undefined
      expect(() => { answer = storageReplicaProblem({} as never, {}) }).to.not.throw()
      let error: unknown
      try {
        await answer
      } catch (e) {
        error = e
      }
      expect((error as Error).message).to.equal('the reader failed')
    })

    it('passes the caller\'s audience to the reader, the whole install when none is given', async () => {
      const kv = {} as never
      const env = { PIPESHUB_APP_MAX_REPLICAS: '3' }
      const reader = sinon.stub().resolves(null)
      setStorageReplicaProblemReader(reader)
      await storageReplicaProblem(kv, env, { scope: 'org', orgId: 'o1' })
      expect(reader.lastCall.args[2]).to.deep.equal({ scope: 'org', orgId: 'o1' })
    })

    for (const audience of [{ scope: 'install' }, { scope: 'org', orgId: 'o1' }, { scope: 'anonymous' }] as const) {
      it(`the default reader answers the ${audience.scope} audience with the same text and no count: it has one setting`, async () => {
        const kv = { get: sinon.stub().resolves(JSON.stringify({ storageType: 'local' })) } as never
        const env = { PIPESHUB_APP_MAX_REPLICAS: '3' }
        const answer = await storageReplicaProblem(kv, env, audience)
        expect(answer).to.equal(localStorageReplicaProblem(env))
        expect(answer).to.not.match(/\d+ of \d+ organi[sz]ations/)
      })
    }
  })
})
