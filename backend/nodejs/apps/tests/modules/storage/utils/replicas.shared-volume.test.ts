import { expect } from 'chai'
import {
  configuredLocalStorageReplicaProblem,
  localStorageIsShared,
  localStorageReplicaProblem,
  localStorageSaveRefusal,
} from '../../../../src/modules/storage/utils/replicas'

describe('storage/utils/replicas: replicas that share one volume (Helm, ReadWriteMany)', () => {
  const SHARED = {
    PIPESHUB_APP_MAX_REPLICAS: '3',
    PIPESHUB_LOCAL_STORAGE_SHARED: 'true',
    PIPESHUB_LOCAL_STORAGE_DIR: '/data/pipeshub/local-storage',
  }

  it('may be saved, but stays a warning: moves and purges are not coordinated across replicas', async () => {
    expect(localStorageIsShared(SHARED)).to.equal(true)
    expect(localStorageSaveRefusal(SHARED)).to.equal(null)
    const warning = localStorageReplicaProblem(SHARED)
    expect(warning).to.contain('all 3 app replicas share')
    expect(warning).to.contain('not coordinated across replicas')
    expect(warning).not.to.contain('different files')
    const kv = { get: async () => JSON.stringify({ storageType: 'local' }) } as never
    expect(await configuredLocalStorageReplicaProblem(kv, SHARED)).to.equal(warning)
  })

  it('has no warning for one replica, shared or not', () => {
    expect(localStorageReplicaProblem({ ...SHARED, PIPESHUB_APP_MAX_REPLICAS: '1' })).to.equal(null)
    expect(localStorageSaveRefusal({ ...SHARED, PIPESHUB_APP_MAX_REPLICAS: '1' })).to.equal(null)
  })

  for (const [what, env] of [
    ['the volume is not shared', { ...SHARED, PIPESHUB_LOCAL_STORAGE_SHARED: undefined }],
    ['the flag is 1', { ...SHARED, PIPESHUB_LOCAL_STORAGE_SHARED: '1' }],
    ['the flag is yes', { ...SHARED, PIPESHUB_LOCAL_STORAGE_SHARED: 'yes' }],
    ['local storage is not on the volume', { ...SHARED, PIPESHUB_LOCAL_STORAGE_DIR: undefined }],
    ['the local storage folder is blank', { ...SHARED, PIPESHUB_LOCAL_STORAGE_DIR: '  ' }],
  ] as const) {
    it(`is refused, with the different-disks text, when ${what}`, () => {
      expect(localStorageIsShared(env)).to.equal(false)
      expect(localStorageReplicaProblem(env)).to.contain('up to 3 app replicas')
      expect(localStorageSaveRefusal(env)).to.contain('up to 3 app replicas')
    })
  }

  for (const value of ['TRUE', 'True', ' true ']) {
    it(`reads the flag trimmed and case-insensitively (${JSON.stringify(value)})`, () => {
      expect(localStorageIsShared({ ...SHARED, PIPESHUB_LOCAL_STORAGE_SHARED: value })).to.equal(true)
    })
  }
})
