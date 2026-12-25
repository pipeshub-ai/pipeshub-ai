import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'

describe('enterprise_search/types/conversation.interfaces', () => {
  afterEach(() => {
    sinon.restore()
  })

  let mod: typeof import('../../../../src/modules/enterprise_search/types/conversation.interfaces')

  before(() => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    mod = require('../../../../src/modules/enterprise_search/types/conversation.interfaces')
  })

  it('should be importable without errors', () => {
    expect(mod).to.exist
  })

  // Type-level compile-time checks are validated by TypeScript compilation.
  // Here we verify that the module exports are accessible at runtime.
  it('should export interfaces that can be used as type references', () => {
    // Interfaces do not exist at runtime, but the module should load cleanly.
    // We verify the module object is defined and can be accessed.
    expect(typeof mod).to.equal('object')
  })
})
