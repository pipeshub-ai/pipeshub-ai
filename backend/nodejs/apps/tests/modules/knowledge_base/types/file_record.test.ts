import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'

describe('knowledge_base/types/file_record', () => {
  afterEach(() => {
    sinon.restore()
  })

  let mod: typeof import('../../../../src/modules/knowledge_base/types/file_record')

  before(() => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    mod = require('../../../../src/modules/knowledge_base/types/file_record')
  })

  it('should be importable without errors', () => {
    expect(mod).to.exist
  })
})
