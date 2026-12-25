import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { FileProcessingType } from '../../../../src/libs/middlewares/file_processor/fp.constant'

describe('libs/middlewares/file_processor/fp.interface', () => {
  afterEach(() => {
    sinon.restore()
  })

  let mod: typeof import('../../../../src/libs/middlewares/file_processor/fp.interface')

  before(() => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    mod = require('../../../../src/libs/middlewares/file_processor/fp.interface')
  })

  describe('FileProcessorConfiguration interface', () => {
    it('should allow creating conforming objects', () => {
      const config: import('../../../../src/libs/middlewares/file_processor/fp.interface').FileProcessorConfiguration = {
        fieldName: 'file',
        maxFileSize: 1024 * 1024 * 100,
        allowedMimeTypes: ['application/pdf', 'image/png'],
        maxFilesAllowed: 5,
        isMultipleFilesAllowed: true,
        processingType: FileProcessingType.BUFFER,
        strictFileUpload: true,
      }
      expect(config.fieldName).to.equal('file')
      expect(config.maxFileSize).to.equal(104857600)
      expect(config.allowedMimeTypes).to.have.lengthOf(2)
      expect(config.maxFilesAllowed).to.equal(5)
      expect(config.isMultipleFilesAllowed).to.be.true
      expect(config.strictFileUpload).to.be.true
    })
  })
})
