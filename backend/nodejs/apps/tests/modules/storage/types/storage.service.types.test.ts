import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { StorageVendor } from '../../../../src/modules/storage/types/storage.service.types'

describe('storage/types/storage.service.types', () => {
  afterEach(() => {
    sinon.restore()
  })

  describe('StorageVendor enum', () => {
    it('should have S3', () => {
      expect(StorageVendor.S3).to.equal('s3')
    })

    it('should have AzureBlob', () => {
      expect(StorageVendor.AzureBlob).to.equal('azureBlob')
    })

    it('should have Local', () => {
      expect(StorageVendor.Local).to.equal('local')
    })

    it('should have exactly 3 vendors', () => {
      const values = Object.values(StorageVendor).filter(
        (v) => typeof v === 'string',
      )
      expect(values).to.have.lengthOf(3)
    })
  })

  describe('Document interface', () => {
    it('should allow creating conforming objects with required fields', () => {
      const doc: import('../../../../src/modules/storage/types/storage.service.types').Document = {
        documentName: 'test.pdf',
        isVersionedFile: true,
        orgId: {} as any,
        initiatorUserId: {} as any,
        extension: 'pdf',
        currentVersion: 1,
        isDeleted: false,
        storageVendor: StorageVendor.S3,
      }
      expect(doc.documentName).to.equal('test.pdf')
      expect(doc.isVersionedFile).to.be.true
      expect(doc.storageVendor).to.equal('s3')
    })

    it('should allow optional fields', () => {
      const doc: import('../../../../src/modules/storage/types/storage.service.types').Document = {
        documentName: 'test.pdf',
        isVersionedFile: false,
        orgId: {} as any,
        initiatorUserId: null,
        extension: 'pdf',
        currentVersion: 0,
        isDeleted: false,
        storageVendor: StorageVendor.Local,
        documentPath: '/docs/test.pdf',
        mimeType: 'application/pdf',
        sizeInBytes: 1024,
        tags: ['important', 'report'],
      }
      expect(doc.initiatorUserId).to.be.null
      expect(doc.tags).to.have.lengthOf(2)
    })
  })
})
