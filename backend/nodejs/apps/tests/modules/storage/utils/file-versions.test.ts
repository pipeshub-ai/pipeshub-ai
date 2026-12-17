/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  assertVersionStored,
  pruneDocumentVersions,
  versionsToPrune,
} from '../../../../src/modules/storage/utils/file-versions'
import { StorageController } from '../../../../src/modules/storage/controllers/storage.controller'
import { GoneError } from '../../../../src/libs/errors/http.errors'
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention'
import { setJanitorRetentionReader } from '../../../../src/libs/services/janitor'
import { setDocumentRepository } from '../../../../src/libs/repositories/document'
import { inertWriteState } from '../../../support/inert-write-state'

const logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() } as any

const v = (n: number, extra: Record<string, unknown> = {}) => ({
  version: n,
  s3: { url: `https://b/o/versions/v${n}.pdf` },
  ...extra,
})

const docWith = (count: number, extra: Record<string, unknown> = {}) =>
  ({
    _id: 'd1',
    orgId: 'o1',
    isVersionedFile: true,
    s3: { url: 'https://b/o/current.pdf' },
    versionHistory: Array.from({ length: count }, (_, i) => v(i)),
    ...extra,
  }) as any

describe('file version limit', () => {
  describe('versionsToPrune', () => {
    it('keeps the newest `keep` versions', () => {
      expect(versionsToPrune(docWith(5), 3).map((x) => x.version)).to.deep.equal([0, 1])
    })

    it('never keeps fewer than two', () => {
      expect(versionsToPrune(docWith(5), 1).map((x) => x.version)).to.deep.equal([0, 1, 2])
      expect(versionsToPrune(docWith(2), 1)).to.deep.equal([])
    })

    it('skips pruned, unnumbered and unstored entries and the current file', () => {
      const doc = docWith(6)
      doc.versionHistory[0] = v(0, { prunedAt: 1, s3: undefined })
      doc.versionHistory[1] = { s3: { url: 'https://b/o/x' } }
      doc.versionHistory[2] = { version: 2 }
      doc.versionHistory[3] = v(3, { s3: { url: 'https://b/o/current.pdf' } })
      expect(versionsToPrune(doc, 2)).to.deep.equal([])
    })
  })

  describe('pruneDocumentVersions', () => {
    it('removes each file and marks the versions in one write', async () => {
      const adapter = { deleteObject: sinon.stub().resolves() }
      const repo = { markVersionsPruned: sinon.stub().resolves(true) }
      const out = await pruneDocumentVersions(adapter as any, repo, 'o1', docWith(4), 2, false, logger)
      expect(out).to.deep.equal({ pruned: [0, 1], failed: [] })
      expect(adapter.deleteObject.callCount).to.equal(2)
      expect(adapter.deleteObject.firstCall.args[0].s3.url).to.equal('https://b/o/versions/v0.pdf')
      expect(repo.markVersionsPruned.calledOnceWith('o1', 'd1', [0, 1])).to.equal(true)
    })

    it('marks a version pruned only while its entry still names the file it removed', async () => {
      const adapter = { deleteObject: sinon.stub().resolves() }
      const repo = { markVersionsPruned: sinon.stub().resolves(true) }
      await pruneDocumentVersions(adapter as any, repo, 'o1', docWith(4), 2, false, logger)
      expect(repo.markVersionsPruned.firstCall.args[4]).to.deep.equal({
        0: 'https://b/o/versions/v0.pdf',
        1: 'https://b/o/versions/v1.pdf',
      })
    })

    it('leaves a version whose file could not be removed', async () => {
      const adapter = { deleteObject: sinon.stub() }
      adapter.deleteObject.onFirstCall().rejects(new Error('denied'))
      adapter.deleteObject.onSecondCall().resolves()
      const repo = { markVersionsPruned: sinon.stub().resolves(true) }
      const out = await pruneDocumentVersions(adapter as any, repo, 'o1', docWith(4), 2, false, logger)
      expect(out).to.deep.equal({ pruned: [1], failed: [0] })
      expect(repo.markVersionsPruned.firstCall.args[2]).to.deep.equal([1])
    })

    it('changes nothing on a dry run', async () => {
      const adapter = { deleteObject: sinon.stub().resolves() }
      const repo = { markVersionsPruned: sinon.stub().resolves(true) }
      const out = await pruneDocumentVersions(adapter as any, repo, 'o1', docWith(4), 2, true, logger)
      expect(out.pruned).to.deep.equal([0, 1])
      expect(adapter.deleteObject.called).to.equal(false)
      expect(repo.markVersionsPruned.called).to.equal(false)
    })
  })

  describe('after a new version is uploaded', () => {
    let controller: StorageController
    let adapter: { deleteObject: sinon.SinonStub }
    let mark: sinon.SinonStub

    const prune = (doc: any) =>
      (controller as any).pruneAfterNewVersion({ tokenPayload: { orgId: 'o1' }, headers: {} }, doc)

    beforeEach(() => {
      controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger, {} as any, 'secret')
      adapter = { deleteObject: sinon.stub().resolves() }
      sinon.stub(controller, 'initializeStorageAdapter').resolves(adapter as any)
      mark = sinon.stub().resolves(true)
      const base = inertWriteState()
      setDocumentRepository(
        new Proxy(base, {
          get: (t, prop, r) => (prop === 'markVersionsPruned' ? mark : Reflect.get(t, prop, r)),
        }),
      )
    })

    afterEach(() => {
      sinon.restore()
      setDocumentRepository()
      setJanitorRetentionReader(undefined)
    })

    it('applies the limit when the task is live', async () => {
      setJanitorRetentionReader(async () =>
        resolveDataRetention({ fileVersionsKeep: 2, tasks: { fileVersions: { dryRun: false } } }, {}),
      )
      await prune(docWith(4))
      expect(adapter.deleteObject.callCount).to.equal(2)
      expect(mark.calledOnceWith('o1', 'd1', [0, 1])).to.equal(true)
    })

    it('does nothing while the task is in dry run, disabled, or the janitor is not running', async () => {
      await prune(docWith(4))
      setJanitorRetentionReader(async () => resolveDataRetention({ fileVersionsKeep: 2 }, {}))
      await prune(docWith(4))
      setJanitorRetentionReader(async () =>
        resolveDataRetention({ fileVersionsKeep: 2, tasks: { fileVersions: { enabled: false, dryRun: false } } }, {}),
      )
      await prune(docWith(4))
      expect(adapter.deleteObject.called).to.equal(false)
      expect(mark.called).to.equal(false)
    })

    it('never throws when the settings cannot be read', async () => {
      setJanitorRetentionReader(async () => {
        throw new Error('store down')
      })
      await prune(docWith(4))
      expect(adapter.deleteObject.called).to.equal(false)
    })
  })

  describe('assertVersionStored', () => {
    it('answers 410 for a pruned version only', () => {
      const doc = docWith(3)
      doc.versionHistory[0] = v(0, { prunedAt: 5 })
      expect(() => assertVersionStored(doc, 0)).to.throw(GoneError)
      try {
        assertVersionStored(doc, 0)
      } catch (error) {
        expect((error as GoneError).statusCode).to.equal(410)
      }
      expect(() => assertVersionStored(doc, 1)).to.not.throw()
      expect(() => assertVersionStored(doc, undefined)).to.not.throw()
    })
  })

  describe('move', () => {
    it('keeps pruned entries url-less', () => {
      const controller = new StorageController({ endpoint: 'http://localhost:3000' } as any, logger, {} as any, 'secret')
      const adapter = { getObjectUrl: (key: string) => `https://b/${key}` }
      const doc = docWith(3, { extension: '.pdf', documentName: 'a' })
      doc.versionHistory[0] = { version: 0, prunedAt: 5 }
      const set = (controller as any).buildStorageUrlSet(adapter, 's3', doc, 'o1/PipesHub/x', 'a', 'o1')
      expect(set.versionHistory[0]).to.deep.equal({ version: 0, prunedAt: 5 })
      expect(set.versionHistory[1].s3.url).to.match(/versions\/v1\.pdf$/)
    })
  })
})
