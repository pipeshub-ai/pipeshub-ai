import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import crypto from 'crypto'
import { Types } from 'mongoose'
import { AuthorizationCodeService } from '../../../../src/modules/oauth_provider/services/authorization_code.service'
import {
  AuthorizationCode,
  IAuthorizationCode,
} from '../../../../src/modules/oauth_provider/schema/authorization_code.schema'
import { OAuthAccessToken } from '../../../../src/modules/oauth_provider/schema/oauth.access_token.schema'
import { OAuthRefreshToken } from '../../../../src/modules/oauth_provider/schema/oauth.refresh_token.schema'
import { InvalidGrantError } from '../../../../src/libs/errors/oauth.errors'
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext'
import { createSnakeCaseLogKeyGuard } from '../../../helpers/mock-logger'

describe('AuthorizationCodeService', () => {
  let service: AuthorizationCodeService
  let mockLogger: any

  beforeEach(() => {
    mockLogger = {
      info: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
      debug: sinon.stub(),
    }
    service = new AuthorizationCodeService(mockLogger)
  })

  const snakeCaseKeys = createSnakeCaseLogKeyGuard()
  after(() => snakeCaseKeys.report())

  afterEach(function () {
    snakeCaseKeys.check(this, mockLogger)
    sinon.restore()
  })

  describe('generateCode', () => {
    it('should generate and store an authorization code', async () => {
      const createStub = sinon.stub(AuthorizationCode, 'create').resolves({} as any)

      const code = await service.generateCode(
        'client-1',
        new Types.ObjectId().toString(),
        new Types.ObjectId().toString(),
        'https://example.com/cb',
        ['org:read'],
      )

      expect(code).to.be.a('string')
      expect(code.length).to.equal(64) // 32 bytes hex
      expect(createStub.calledOnce).to.be.true
    })

    it('stores the limit the user agreed to and returns it on exchange', async () => {
      const knowledgeLimit = { apps: [], recordGroups: ['g1'], records: [] }
      const createStub = sinon.stub(AuthorizationCode, 'create').resolves({} as any)
      await service.generateCode(
        'client-1', new Types.ObjectId().toString(), new Types.ObjectId().toString(),
        'https://example.com/cb', ['org:read'], undefined, undefined, knowledgeLimit,
      )
      expect((createStub.firstCall.args[0] as any).knowledgeLimit).to.deep.equal(knowledgeLimit)

      sinon.stub(AuthorizationCode, 'updateOne').resolves({ modifiedCount: 1 } as any)
      sinon.stub(AuthorizationCode, 'findOne').resolves({
        _id: new Types.ObjectId(), code: 'c', clientId: 'client-1', userId: new Types.ObjectId(), orgId: new Types.ObjectId(),
        redirectUri: 'https://example.com/cb', scopes: ['org:read'], knowledgeLimit,
        expiresAt: new Date(Date.now() + 600000), isUsed: false, save: sinon.stub().resolves(),
      } as any)
      const result = await service.exchangeCode('c', 'client-1', 'https://example.com/cb', undefined, true)
      expect(result.knowledgeLimit).to.deep.equal(knowledgeLimit)
    })

    it('should store PKCE challenge when provided', async () => {
      const createStub = sinon.stub(AuthorizationCode, 'create').resolves({} as any)

      const userId = new Types.ObjectId().toString()
      await service.generateCode(
        'client-1',
        userId,
        new Types.ObjectId().toString(),
        'https://example.com/cb',
        ['org:read'],
        'challenge-value',
        'S256',
      )

      const createArgs = createStub.firstCall.args[0] as any
      expect(createArgs.codeChallenge).to.equal('challenge-value')
      expect(createArgs.codeChallengeMethod).to.equal('S256')
      expect(mockLogger.info.args).to.deep.equal([
        ['Authorization code generated', { client_id: 'client-1', user_id: userId, scopes: ['org:read'], has_pkce: true }],
      ])
    })
  })

  describe('exchangeCode', () => {
    // Redemption is one conditional write; the result says whether this call won.
    let consume: sinon.SinonStub
    beforeEach(() => {
      consume = sinon.stub(AuthorizationCode, 'updateOne').resolves({ modifiedCount: 1 } as any)
    })

    it('should exchange valid code without PKCE for a confidential client', async () => {
      const userId = new Types.ObjectId()
      const orgId = new Types.ObjectId()
      const mockCode = {
        _id: new Types.ObjectId(),
        code: 'valid-code',
        clientId: 'client-1',
        userId,
        orgId,
        redirectUri: 'https://example.com/cb',
        scopes: ['org:read'],
        expiresAt: new Date(Date.now() + 600000),
        isUsed: false,
        codeChallenge: undefined,
        save: sinon.stub().resolves(),
      }
      sinon.stub(AuthorizationCode, 'findOne').resolves(mockCode as any)

      const result = await service.exchangeCode(
        'valid-code',
        'client-1',
        'https://example.com/cb',
        undefined,
        true,
      )

      expect(result.userId).to.equal(userId.toString())
      expect(result.orgId).to.equal(orgId.toString())
      expect(result.scopes).to.deep.equal(['org:read'])
      expect(consume.calledOnce).to.be.true
      expect(mockLogger.info.args).to.deep.equal([
        ['Authorization code exchanged', { client_id: 'client-1', user_id: userId.toString() }],
      ])
    })

    it('should throw InvalidGrantError when code not found', async () => {
      sinon.stub(AuthorizationCode, 'findOne').resolves(null)
      try {
        await service.exchangeCode('bad-code', 'client-1', 'https://example.com/cb')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidGrantError)
      }
    })

    it('should throw InvalidGrantError and revoke tokens for code reuse', async () => {
      const userId = new Types.ObjectId()
      const mockCode = {
        _id: new Types.ObjectId(),
        code: 'used-code',
        clientId: 'client-1',
        userId,
        isUsed: true,
      }
      sinon.stub(AuthorizationCode, 'findOne').resolves(mockCode as any)
      sinon.stub(OAuthAccessToken, 'updateMany').resolves({} as any)
      sinon.stub(OAuthRefreshToken, 'updateMany').resolves({} as any)

      try {
        await service.exchangeCode('used-code', 'client-1', 'https://example.com/cb')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as InvalidGrantError).message).to.include('already been used')
      }
      expect(mockLogger.warn.args).to.deep.equal([
        ['Authorization code reuse detected! Revoking all associated tokens', {
          client_id: 'client-1', user_id: userId.toString(), code_id: mockCode._id.toString(),
        }],
        ['All tokens revoked due to code reuse', { client_id: 'client-1', user_id: userId.toString() }],
      ])
    })

    describe('losing the write for the code', () => {
      const unused = () => ({
        _id: new Types.ObjectId(),
        code: 'raced-code',
        clientId: 'client-1',
        userId: new Types.ObjectId(),
        orgId: new Types.ObjectId(),
        redirectUri: 'https://example.com/cb',
        scopes: ['org:read'],
        expiresAt: new Date(Date.now() + 600000),
        isUsed: false,
      })

      it('is a replay when the code was used meanwhile: flags it and revokes what it issued', async () => {
        const mockCode = unused()
        sinon.stub(AuthorizationCode, 'findOne')
          .onFirstCall().resolves(mockCode as any)
          .onSecondCall().resolves({ ...mockCode, isUsed: true } as any)
        consume.resolves({ modifiedCount: 0 } as any)
        const access = sinon.stub(OAuthAccessToken, 'updateMany').resolves({} as any)
        sinon.stub(OAuthRefreshToken, 'updateMany').resolves({} as any)

        try {
          await service.exchangeCode('raced-code', 'client-1', 'https://example.com/cb', undefined, true)
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
          expect((error as InvalidGrantError).message).to.include('already been used')
        }
        expect(access.calledOnce).to.be.true
        expect(access.firstCall.args[1]).to.include({ revokedReason: 'code_reuse_detected' })
        const flag = consume.getCalls().find((c) => (c.args[1] as any).$set?.replayedAt)
        expect(flag, 'replayedAt written').to.exist
      })

      it('is not a replay when the code expired or was swept between validation and redemption: nothing is revoked', async () => {
        for (const reread of [{ ...unused(), isUsed: false }, null]) {
          sinon.restore()
          consume = sinon.stub(AuthorizationCode, 'updateOne').resolves({ modifiedCount: 0 } as any)
          sinon.stub(AuthorizationCode, 'findOne')
            .onFirstCall().resolves(unused() as any)
            .onSecondCall().resolves(reread as any)
          const access = sinon.stub(OAuthAccessToken, 'updateMany').resolves({} as any)
          const refresh = sinon.stub(OAuthRefreshToken, 'updateMany').resolves({} as any)

          try {
            await service.exchangeCode('raced-code', 'client-1', 'https://example.com/cb', undefined, true)
            expect.fail('Should have thrown')
          } catch (error) {
            expect(error).to.be.instanceOf(InvalidGrantError)
            expect((error as InvalidGrantError).message).to.not.include('already been used')
          }
          expect(access.called).to.be.false
          expect(refresh.called).to.be.false
          expect(consume.calledOnce, 'only the redemption write, no replay flag').to.be.true
        }
      })
    })

    it('wasReplayed reads the flag the losing redeemer left', async () => {
      const findOne = sinon.stub(AuthorizationCode, 'findOne')
      findOne.onFirstCall().resolves({ _id: new Types.ObjectId(), replayedAt: new Date() } as any)
      findOne.onSecondCall().resolves({ _id: new Types.ObjectId() } as any)
      findOne.onThirdCall().resolves(null)
      expect(await service.wasReplayed('c', 'client-1')).to.be.true
      expect(await service.wasReplayed('c', 'client-1')).to.be.false
      expect(await service.wasReplayed('c', 'client-1')).to.be.false
    })

    it('should throw InvalidGrantError when code is expired', async () => {
      const mockCode = {
        _id: new Types.ObjectId(),
        code: 'expired-code',
        clientId: 'client-1',
        userId: new Types.ObjectId(),
        orgId: new Types.ObjectId(),
        expiresAt: new Date(Date.now() - 1000),
        isUsed: false,
      }
      sinon.stub(AuthorizationCode, 'findOne').resolves(mockCode as any)
      const deletedAs: Array<string | undefined> = []
      sinon.stub(AuthorizationCode, 'deleteOne').callsFake((() => {
        deletedAs.push(getCurrentOrgId())
        return Promise.resolve({})
      }) as any)

      try {
        await service.exchangeCode('expired-code', 'client-1', 'https://example.com/cb')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as InvalidGrantError).message).to.include('expired')
      }
      // the token endpoint has no session: the code is deleted as the org it names
      expect(deletedAs).to.deep.equal([String(mockCode.orgId)])
    })

    it('should throw InvalidGrantError for redirect URI mismatch', async () => {
      const mockCode = {
        _id: new Types.ObjectId(),
        code: 'valid-code',
        clientId: 'client-1',
        userId: new Types.ObjectId(),
        redirectUri: 'https://example.com/cb',
        expiresAt: new Date(Date.now() + 600000),
        isUsed: false,
      }
      sinon.stub(AuthorizationCode, 'findOne').resolves(mockCode as any)

      try {
        await service.exchangeCode('valid-code', 'client-1', 'https://other.com/cb')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as InvalidGrantError).message).to.include('mismatch')
      }
    })

    it('should throw InvalidGrantError when PKCE verifier is missing but challenge exists', async () => {
      const mockCode = {
        _id: new Types.ObjectId(),
        code: 'pkce-code',
        clientId: 'client-1',
        userId: new Types.ObjectId(),
        redirectUri: 'https://example.com/cb',
        expiresAt: new Date(Date.now() + 600000),
        isUsed: false,
        codeChallenge: 'some-challenge',
        codeChallengeMethod: 'S256',
      }
      sinon.stub(AuthorizationCode, 'findOne').resolves(mockCode as any)

      try {
        await service.exchangeCode('pkce-code', 'client-1', 'https://example.com/cb')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidGrantError)
        expect((error as InvalidGrantError).message).to.include('verifier required')
      }
    })

    it('should throw InvalidGrantError for invalid code verifier format', async () => {
      const mockCode = {
        _id: new Types.ObjectId(),
        code: 'pkce-code',
        clientId: 'client-1',
        userId: new Types.ObjectId(),
        redirectUri: 'https://example.com/cb',
        expiresAt: new Date(Date.now() + 600000),
        isUsed: false,
        codeChallenge: 'some-challenge',
        codeChallengeMethod: 'S256',
      }
      sinon.stub(AuthorizationCode, 'findOne').resolves(mockCode as any)

      try {
        // Too short verifier
        await service.exchangeCode('pkce-code', 'client-1', 'https://example.com/cb', 'short')
        expect.fail('Should have thrown')
      } catch (error) {
        expect(error).to.be.instanceOf(InvalidGrantError)
      }
    })

    // Codes stored before the S256-only change (10 minute lifetime) may still
    // carry `plain`; they keep verifying until they expire. New codes can no
    // longer be issued with `plain` (see oauth.validators).
    it('should still verify a legacy stored code with the plain method', async () => {
      const verifier = 'a'.repeat(43) // valid length
      const mockCode = {
        _id: new Types.ObjectId(),
        code: 'pkce-code',
        clientId: 'client-1',
        userId: new Types.ObjectId(),
        orgId: new Types.ObjectId(),
        redirectUri: 'https://example.com/cb',
        scopes: ['org:read'],
        expiresAt: new Date(Date.now() + 600000),
        isUsed: false,
        codeChallenge: verifier, // plain method: challenge == verifier
        codeChallengeMethod: 'plain',
        save: sinon.stub().resolves(),
      }
      sinon.stub(AuthorizationCode, 'findOne').resolves(mockCode as any)

      const result = await service.exchangeCode(
        'pkce-code', 'client-1', 'https://example.com/cb', verifier,
      )
      expect(result).to.have.property('userId')
    })

    // PKCE fail-closed for public clients (GHSA-cxgc-52jq-fcx9)
    describe('public clients without a stored challenge', () => {
      type AuthCodeFixture = Pick<
        IAuthorizationCode,
        | 'code' | 'clientId' | 'userId' | 'orgId' | 'redirectUri' | 'scopes'
        | 'expiresAt' | 'isUsed' | 'codeChallenge' | 'codeChallengeMethod'
      > & { _id: Types.ObjectId; save: sinon.SinonStub }
      type AuthCodeQuery = ReturnType<typeof AuthorizationCode.findOne>

      // exchangeCode awaits findOne and touches only the fixture's fields and save().
      function stubFindOne(fixture: AuthCodeFixture): void {
        sinon
          .stub(AuthorizationCode, 'findOne')
          .returns(Promise.resolve(fixture) as unknown as AuthCodeQuery)
      }

      function codeWithoutChallenge(): AuthCodeFixture {
        return {
          _id: new Types.ObjectId(),
          code: 'no-pkce-code',
          clientId: 'client-1',
          userId: new Types.ObjectId(),
          orgId: new Types.ObjectId(),
          redirectUri: 'https://example.com/cb',
          scopes: ['org:read'],
          expiresAt: new Date(Date.now() + 600000),
          isUsed: false,
          codeChallenge: undefined,
          codeChallengeMethod: undefined,
          save: sinon.stub().resolves(),
        }
      }

      it('rejects a public client redeeming a code that has no challenge, even with a verifier', async () => {
        const mockCode = codeWithoutChallenge()
        stubFindOne(mockCode)

        try {
          await service.exchangeCode(
            'no-pkce-code', 'client-1', 'https://example.com/cb', 'a'.repeat(43), false,
          )
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
          expect((error as InvalidGrantError).message).to.include('PKCE is required')
        }
        expect(mockCode.isUsed).to.be.false
        expect(mockCode.save.called).to.be.false
      })

      it('fails closed when the caller omits the client type', async () => {
        stubFindOne(codeWithoutChallenge())

        try {
          await service.exchangeCode('no-pkce-code', 'client-1', 'https://example.com/cb')
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
        }
      })

      it('lets a confidential client redeem a code that has no challenge', async () => {
        const mockCode = codeWithoutChallenge()
        stubFindOne(mockCode)

        const result = await service.exchangeCode(
          'no-pkce-code', 'client-1', 'https://example.com/cb', undefined, true,
        )
        expect(result.scopes).to.deep.equal(['org:read'])
        expect(consume.calledOnce).to.be.true
      })

      it('lets a public client redeem a code with an S256 challenge and matching verifier', async () => {
        const verifier = 'b'.repeat(64)
        const challenge = crypto
          .createHash('sha256')
          .update(verifier)
          .digest('base64')
          .replace(/\+/g, '-')
          .replace(/\//g, '_')
          .replace(/=/g, '')
        const mockCode: AuthCodeFixture = { ...codeWithoutChallenge(), codeChallenge: challenge, codeChallengeMethod: 'S256' }
        stubFindOne(mockCode)

        const result = await service.exchangeCode(
          'no-pkce-code', 'client-1', 'https://example.com/cb', verifier, false,
        )
        expect(result.scopes).to.deep.equal(['org:read'])
        expect(consume.calledOnce).to.be.true
      })

      it('rejects a public client whose verifier does not match the S256 challenge', async () => {
        const challenge = crypto
          .createHash('sha256')
          .update('c'.repeat(64))
          .digest('base64')
          .replace(/\+/g, '-')
          .replace(/\//g, '_')
          .replace(/=/g, '')
        const mockCode: AuthCodeFixture = { ...codeWithoutChallenge(), codeChallenge: challenge, codeChallengeMethod: 'S256' }
        stubFindOne(mockCode)

        try {
          await service.exchangeCode(
            'no-pkce-code', 'client-1', 'https://example.com/cb', 'd'.repeat(64), false,
          )
          expect.fail('Should have thrown')
        } catch (error) {
          expect(error).to.be.instanceOf(InvalidGrantError)
          expect((error as InvalidGrantError).message).to.include('Invalid code verifier')
        }
        expect(mockCode.isUsed).to.be.false
      })
    })
  })

  describe('cleanupExpiredCodes', () => {
    it('should delete expired and used codes', async () => {
      sinon.stub(AuthorizationCode, 'deleteMany').resolves({ deletedCount: 5 } as any)
      const count = await service.cleanupExpiredCodes()
      expect(count).to.equal(5)
    })

    it('should return 0 when no codes to clean', async () => {
      sinon.stub(AuthorizationCode, 'deleteMany').resolves({ deletedCount: 0 } as any)
      const count = await service.cleanupExpiredCodes()
      expect(count).to.equal(0)
    })
  })

  describe('revokeCodesForUser', () => {
    it('should delete unused codes for user', async () => {
      const deleteStub = sinon.stub(AuthorizationCode, 'deleteMany').resolves({} as any)
      const userId = new Types.ObjectId().toString()
      await service.revokeCodesForUser(userId)
      expect(deleteStub.calledOnce).to.be.true
      expect(mockLogger.info.args).to.deep.equal([
        ['Revoked authorization codes for user', { target_user_id: userId }],
      ])
    })
  })

  describe('revokeCodesForApp', () => {
    it('should delete unused codes for app', async () => {
      const deleteStub = sinon.stub(AuthorizationCode, 'deleteMany').resolves({} as any)
      await service.revokeCodesForApp('client-1')
      expect(deleteStub.calledOnce).to.be.true
      expect(mockLogger.info.args).to.deep.equal([
        ['Revoked authorization codes for app', { client_id: 'client-1' }],
      ])
    })
  })

  describe('validateCodeVerifier (static)', () => {
    it('should accept valid verifiers (43-128 chars)', () => {
      expect(AuthorizationCodeService.validateCodeVerifier('a'.repeat(43))).to.be.true
      expect(AuthorizationCodeService.validateCodeVerifier('a'.repeat(128))).to.be.true
    })

    it('should reject too short verifiers', () => {
      expect(AuthorizationCodeService.validateCodeVerifier('a'.repeat(42))).to.be.false
    })

    it('should reject too long verifiers', () => {
      expect(AuthorizationCodeService.validateCodeVerifier('a'.repeat(129))).to.be.false
    })

    it('should reject verifiers with invalid characters', () => {
      expect(AuthorizationCodeService.validateCodeVerifier('a'.repeat(42) + '!')).to.be.false
    })

    it('should accept verifiers with valid special chars (- . _ ~)', () => {
      expect(AuthorizationCodeService.validateCodeVerifier('abcdef-._~'.repeat(5) + 'abc')).to.be.true
    })
  })

  describe('validateCodeChallenge (static)', () => {
    it('should accept valid challenges (43-128 chars)', () => {
      expect(AuthorizationCodeService.validateCodeChallenge('a'.repeat(43))).to.be.true
      expect(AuthorizationCodeService.validateCodeChallenge('a'.repeat(128))).to.be.true
    })

    it('should reject too short challenges', () => {
      expect(AuthorizationCodeService.validateCodeChallenge('a'.repeat(42))).to.be.false
    })

    it('should reject too long challenges', () => {
      expect(AuthorizationCodeService.validateCodeChallenge('a'.repeat(129))).to.be.false
    })

    it('should accept base64url characters', () => {
      expect(AuthorizationCodeService.validateCodeChallenge('ABCDEFGabcdefg0123456789-_' + 'a'.repeat(20))).to.be.true
    })
  })
})
