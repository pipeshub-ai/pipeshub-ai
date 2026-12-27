/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import { FakePool } from '../db/fake-pool'
import { PgRuntime, configurePg, withJobsUow, withUow } from '../../../src/libs/db'
import {
  OrgMismatch,
  getCurrentOrgId,
  makeOrgContext,
  orgContextStorage,
  runWithOrgContext,
  system,
} from '../../../src/libs/context/orgContext'
import { asOrg } from '../../../src/libs/repositories/pg-util'
import { envGuard } from '../../helpers/env-guard'

const A = 'aaaaaaaaaaaaaaaaaaaaaaaa'
const B = 'bbbbbbbbbbbbbbbbbbbbbbbb'

const asUser = <T>(orgId: string, fn: () => T): T =>
  runWithOrgContext(makeOrgContext({ orgId, userId: 'u1', kind: 'user', source: 'jwt' }), fn)

const org = (): Promise<string | undefined> => Promise.resolve(getCurrentOrgId())

/** What `asOrg` threw, synchronously or by rejecting. */
const refusal = (fn: () => Promise<unknown>): Promise<unknown> => Promise.resolve().then(fn).catch((e: unknown) => e)

describe('asOrg: a unit of work keeps the organisation it is bound to', () => {
  const env = envGuard()
  beforeEach(() => {
    env.snapshot()
    process.env.PG_JOBS_URL = 'in-test'
    configurePg(new PgRuntime({ pool: new FakePool(), jobsPool: new FakePool(), defaultService: 'node', sleep: async () => {} }))
  })
  afterEach(() => {
    env.restore()
    configurePg(undefined)
  })

  it('refuses another organisation inside a unit bound to one, even once the context is left', async () => {
    const out = await asUser(A, () =>
      withUow({ write: false }, () => refusal(() => orgContextStorage.exit(() => asOrg(B, org)))),
    )
    expect(out).to.be.instanceOf(OrgMismatch)
  })

  it('refuses another organisation inside a request bound to one', async () => {
    expect(await asUser(A, () => refusal(() => asOrg(B, org)))).to.be.instanceOf(OrgMismatch)
  })

  it('runs as the same organisation inside a unit bound to it', async () => {
    expect(await asUser(A, () => withUow({ write: false }, () => asOrg(A, org)))).to.equal(A)
    expect(await asUser(A, () => withUow({ write: false }, () => orgContextStorage.exit(() => asOrg(A, org))))).to.equal(A)
  })

  it('lets work with no organisation bound pick one', async () => {
    expect(await asOrg(B, org)).to.equal(B)
    expect(await system('test', () => asOrg(B, org))).to.equal(B)
    expect(await system('test', () => withJobsUow({ write: false }, () => asOrg(B, org)))).to.equal(B)
  })
})
