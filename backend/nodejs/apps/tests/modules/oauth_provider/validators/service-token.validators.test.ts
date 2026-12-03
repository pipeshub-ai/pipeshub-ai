import 'reflect-metadata'
import { expect } from 'chai'
import {
  createServiceTokenSchema,
  updateServiceTokenKnowledgeLimitSchema,
} from '../../../../src/modules/oauth_provider/validators/service-token.validators'
import { SERVICE_TOKEN_MAX_EXPIRY_DAYS } from '../../../../src/modules/oauth_provider/services/service-token.service'

const UUID = '3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f'

const body = (expiryDays?: unknown) => ({
  body: {
    serviceAccountId: '507f1f77bcf86cd799439012',
    name: 'nightly',
    scopes: ['kb:read'],
    ...(expiryDays === undefined ? {} : { expiryDays }),
  },
})

// The token screen lets anyone type a lifetime, so the API must hold the line
// on its own: the screen's check is a convenience, not the limit.
describe('oauth_provider/validators/service-token.validators', () => {
  it('accepts any whole number of days from 1 to the maximum', () => {
    for (const days of [1, 7, 45, SERVICE_TOKEN_MAX_EXPIRY_DAYS]) {
      expect(createServiceTokenSchema.safeParse(body(days)).success, String(days)).to.equal(true)
    }
  })

  it('accepts a request that leaves the expiry out, for the default', () => {
    expect(createServiceTokenSchema.safeParse(body()).success).to.equal(true)
  })

  it('refuses more than the maximum', () => {
    expect(SERVICE_TOKEN_MAX_EXPIRY_DAYS).to.equal(365)
    for (const days of [SERVICE_TOKEN_MAX_EXPIRY_DAYS + 1, 10000, Number.MAX_SAFE_INTEGER]) {
      expect(createServiceTokenSchema.safeParse(body(days)).success, String(days)).to.equal(false)
    }
  })

  it('refuses zero, negative and fractional days', () => {
    for (const days of [0, -1, 2.5, 0.1]) {
      expect(createServiceTokenSchema.safeParse(body(days)).success, String(days)).to.equal(false)
    }
  })

  it('accepts a knowledge limit, and refuses an empty or malformed one', () => {
    const withLimit = (knowledgeLimit: unknown) => ({ body: { ...body().body, knowledgeLimit } })
    expect(createServiceTokenSchema.safeParse(withLimit({ apps: [UUID], recordGroups: [], records: [] })).success).to.equal(true)
    for (const bad of [{ apps: [], recordGroups: [], records: [] }, { apps: ['not-a-uuid'] }, 'everything', null]) {
      expect(createServiceTokenSchema.safeParse(withLimit(bad)).success, JSON.stringify(bad)).to.equal(false)
    }
  })

  it('refuses anything that is not a number, including "never"', () => {
    for (const days of ['30', 'never', null, true, Infinity, NaN]) {
      expect(createServiceTokenSchema.safeParse(body(days)).success, String(days)).to.equal(false)
    }
  })
})

describe('oauth_provider/validators/service-token.validators: changing what a token can see', () => {
  const req = (body: unknown, serviceAccountId: unknown = '507f1f77bcf86cd799439012') => ({
    params: { tokenId: '507f1f77bcf86cd799439011' },
    query: { serviceAccountId },
    body,
  })

  it('takes a limit, or null for everything', () => {
    expect(updateServiceTokenKnowledgeLimitSchema.safeParse(req({ knowledgeLimit: { apps: [UUID] } })).success).to.equal(true)
    expect(updateServiceTokenKnowledgeLimitSchema.safeParse(req({ knowledgeLimit: null })).success).to.equal(true)
  })

  it('refuses a body that leaves the limit out, so a forgotten field never widens a token', () => {
    expect(updateServiceTokenKnowledgeLimitSchema.safeParse(req({})).success).to.equal(false)
  })

  it('requires the service account the token belongs to', () => {
    expect(updateServiceTokenKnowledgeLimitSchema.safeParse({ ...req({ knowledgeLimit: null }), query: {} }).success).to.equal(false)
    expect(updateServiceTokenKnowledgeLimitSchema.safeParse(req({ knowledgeLimit: null }, 'nope')).success).to.equal(false)
  })
})
