import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import os from 'os'
import path from 'path'
import { readFileSync } from 'fs'
import LocalStorageAdapter, {
  LOCAL_STORAGE_DIR_ENV,
  localMountPath,
} from '../../../../src/modules/storage/providers/local-storage.provider'
import { StorageConfigurationError } from '../../../../src/libs/errors/storage.errors'
import { envGuard } from '../../../helpers/env-guard'

interface MountPathCase {
  name: string
  env: string | null
  platform: NodeJS.Platform
  home: string
  mountName: string
  expected: string | null
  /** What the refusal names; the folder setting when absent. */
  error?: string
}

// The query service's storage search reads the same table (test_storage_search_mount_root.py).
const CASES: MountPathCase[] = JSON.parse(
  readFileSync(path.join(__dirname, 'local-mount-path.cases.json'), 'utf8'),
).cases

// 400 generated cases and Node's answers: the query service is held to them exactly.
const GENERATED: MountPathCase[] = JSON.parse(
  readFileSync(path.join(__dirname, 'local-mount-path.generated.json'), 'utf8'),
).cases

/**
 * On Helm HOME is an emptyDir, so a mount under it went with every pod. PIPESHUB_LOCAL_STORAGE_DIR moves the mount
 * to a folder the chart puts on the data volume; unset, the mount stays where it always was.
 */
describe('localMountPath', () => {
  for (const c of CASES) {
    it(c.name, () => {
      const env: NodeJS.ProcessEnv = c.env === null ? {} : { [LOCAL_STORAGE_DIR_ENV]: c.env }
      const resolve = () => localMountPath(c.mountName, env, c.platform, () => c.home)
      if (c.expected === null) {
        expect(resolve).to.throw(StorageConfigurationError, c.error ?? LOCAL_STORAGE_DIR_ENV)
      } else {
        expect(resolve()).to.equal(c.expected)
      }
    })
  }

  it('answers every generated case as recorded', () => {
    const wrong: string[] = []
    for (const c of GENERATED) {
      const env: NodeJS.ProcessEnv = c.env === null ? {} : { [LOCAL_STORAGE_DIR_ENV]: c.env }
      let got: string | null
      try {
        got = localMountPath(c.mountName, env, c.platform, () => c.home)
      } catch (error) {
        if (!(error instanceof StorageConfigurationError)) throw error
        got = null
      }
      if (got !== c.expected) wrong.push(`${c.name}: ${JSON.stringify(c.env)} + ${JSON.stringify(c.mountName)} gave ${JSON.stringify(got)}, not ${JSON.stringify(c.expected)}`)
    }
    expect(GENERATED).to.have.length(400)
    expect(wrong).to.deep.equal([])
  })

  it('does not ask for the home folder when the folder is set', () => {
    const home = sinon.stub().throws(new Error('no home'))
    expect(localMountPath('PipesHub', { [LOCAL_STORAGE_DIR_ENV]: '/srv/files' }, 'linux', home)).to.equal(
      '/srv/files/PipesHub',
    )
    expect(home.called).to.equal(false)
  })

  describe('the adapter', () => {
    const env = envGuard()
    beforeEach(() => env.snapshot())
    afterEach(() => {
      env.restore()
      sinon.restore()
    })

    const adapter = () =>
      new LocalStorageAdapter({ mountName: 'PipesHub', baseUrl: 'http://localhost:3000' } as any)

    it('keeps its files in the folder PIPESHUB_LOCAL_STORAGE_DIR names', () => {
      process.env[LOCAL_STORAGE_DIR_ENV] = '/data/pipeshub/local-storage'
      sinon.stub(os, 'homedir').returns('/home/user')
      expect((adapter() as any).mountPath).to.equal('/data/pipeshub/local-storage/PipesHub')
    })

    it('keeps its files under the home folder when it is unset', () => {
      delete process.env[LOCAL_STORAGE_DIR_ENV]
      sinon.stub(os, 'homedir').returns('/home/user')
      expect((adapter() as any).mountPath).to.equal(localMountPath('PipesHub', {}, process.platform, () => '/home/user'))
    })

    it('is a configuration error when the folder is relative', () => {
      process.env[LOCAL_STORAGE_DIR_ENV] = 'local-storage'
      expect(adapter).to.throw(StorageConfigurationError, LOCAL_STORAGE_DIR_ENV)
    })

    // A stored mount name from before the rule: the adapter refuses to start rather than write somewhere else.
    for (const mountName of ['..', '../outside', '/tmp/outside', 'a/b', 'a\\b', 'C:x', 'x'.repeat(256), 'a\u0000b']) {
      for (const folder of ['/data/pipeshub/local-storage', undefined]) {
        it(`refuses the mount name ${JSON.stringify(mountName)} with the folder ${folder ? 'set' : 'unset'}`, () => {
          if (folder) process.env[LOCAL_STORAGE_DIR_ENV] = folder
          else delete process.env[LOCAL_STORAGE_DIR_ENV]
          sinon.stub(os, 'homedir').returns('/home/user')
          expect(() => new LocalStorageAdapter({ mountName, baseUrl: 'http://localhost:3000' } as any)).to.throw(
            StorageConfigurationError,
            'mountName in the storage settings',
          )
        })
      }
    }

    it('keeps a normal mount name', () => {
      process.env[LOCAL_STORAGE_DIR_ENV] = '/data/pipeshub/local-storage'
      expect(
        (new LocalStorageAdapter({ mountName: 'Team Files', baseUrl: 'http://localhost:3000' } as any) as any).mountPath,
      ).to.equal('/data/pipeshub/local-storage/Team Files')
    })
  })
})
