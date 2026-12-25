import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'

describe('mail/config/config', () => {
  afterEach(() => {
    sinon.restore()
  })

  let mod: typeof import('../../../../src/modules/mail/config/config')

  before(() => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    mod = require('../../../../src/modules/mail/config/config')
  })

  it('should be importable without errors', () => {
    expect(mod).to.exist
  })
})
