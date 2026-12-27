/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import { FakePool } from '../db/fake-pool'
import { PgRuntime, configurePg } from '../../../src/libs/db'
import { PgDocumentRepository } from '../../../src/libs/repositories/document/pg'

describe('PgDocumentRepository.serverClockMs', () => {
  let pool: FakePool

  beforeEach(() => {
    pool = new FakePool((text) => (/document_server_clock/.test(text) ? { rows: [{ n: '1700000000123' }] } : { rows: [] }))
    configurePg(new PgRuntime({ pool, defaultService: 'node', sleep: async () => {} }))
  })
  afterEach(() => configurePg(undefined))

  it('reads the server clock with no org bound (a boot-time sync has none)', async () => {
    expect(await new PgDocumentRepository().serverClockMs()).to.equal(1700000000123)
    expect(pool.calls.some((c) => /document_server_clock/.test(c.text))).to.equal(true)
  })
})
