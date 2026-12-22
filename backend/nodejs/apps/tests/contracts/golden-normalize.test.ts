import 'reflect-metadata'
import { expect } from 'chai'
import { normalize } from './support/golden'

const OID_A = '64b7f0c2a1d3e4f5a6b7c8d9'
const OID_B = '64b7f0c2a1d3e4f5a6b7c8da'
const UUID_A = '7a1c0e52-5b1d-4c3e-9f0a-2d4e6b8c0f11'
const UUID_B = '1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d'

describe('contract: golden normalisation', () => {
  it('numbers object ids from 1 in the order they first appear', () => {
    expect(normalize(`${OID_A} ${OID_B} ${OID_A}`)).to.equal('oid-1 oid-2 oid-1')
  })

  it('leaves the object id numbering unchanged when a stray UUID turns up', () => {
    const without = normalize(`{"conversationId":"${OID_A}","userId":"${OID_B}"}`)
    const withUuid = normalize(`{"runId":"${UUID_A}","conversationId":"${OID_A}","userId":"${OID_B}"}`)
    expect(without).to.equal('{"conversationId":"oid-1","userId":"oid-2"}')
    expect(withUuid).to.equal('{"runId":"node-uuid-1","conversationId":"oid-1","userId":"oid-2"}')
  })

  it('numbers UUIDs on their own, whatever object ids come first', () => {
    expect(normalize(`${OID_A} ${UUID_A} ${UUID_B} ${UUID_A}`)).to.equal('oid-1 node-uuid-1 node-uuid-2 node-uuid-1')
  })
})
