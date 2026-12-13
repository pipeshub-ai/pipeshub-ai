import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';
import { UnauthorizedError } from '../../../src/libs/errors/http.errors';
import { Logger } from '../../../src/libs/services/logger.service';
import { TokenScopes, USER_ACTION_TOKEN_SCOPES } from '../../../src/libs/enums/token-scopes.enum';
import { deriveUserActionSecret } from '../../../src/libs/utils/jwtKeys';
import {
  fetchConfigJwtGenerator,
  refreshTokenJwtGenerator,
} from '../../../src/libs/utils/createJwt';

describe('AuthTokenService', () => {
  let service: AuthTokenService;
  const jwtSecret = 'test-jwt-secret-for-authtoken-tests!';
  const scopedJwtSecret = 'test-scoped-jwt-secret-for-tests!';

  before(() => {
    // Ensure Logger singleton exists
    Logger.getInstance({ service: 'test', level: 'error' });
  });

  beforeEach(() => {
    service = new AuthTokenService(jwtSecret, scopedJwtSecret);
  });

  describe('generateToken', () => {
    it('should generate a valid JWT token', () => {
      const payload = { userId: 'user1', orgId: 'org1' };
      const token = service.generateToken(payload);
      expect(token).to.be.a('string');
      expect(token.split('.')).to.have.length(3); // JWT has 3 parts
    });

    it('should generate token with default 7d expiry', () => {
      const payload = { userId: 'user1' };
      const token = service.generateToken(payload);
      const decoded = jwt.decode(token) as Record<string, any>;
      expect(decoded).to.have.property('exp');
      expect(decoded).to.have.property('iat');
      // 7 days = 604800 seconds
      expect(decoded.exp - decoded.iat).to.equal(604800);
    });

    it('should generate token with custom expiry', () => {
      const payload = { userId: 'user1' };
      const token = service.generateToken(payload, '1h');
      const decoded = jwt.decode(token) as Record<string, any>;
      expect(decoded.exp - decoded.iat).to.equal(3600);
    });

    it('should include payload data in the token', () => {
      const payload = { userId: 'user1', orgId: 'org1', role: 'admin' };
      const token = service.generateToken(payload);
      const decoded = jwt.decode(token) as Record<string, any>;
      expect(decoded.userId).to.equal('user1');
      expect(decoded.orgId).to.equal('org1');
      expect(decoded.role).to.equal('admin');
    });
  });

  describe('generateScopedToken', () => {
    it('should generate a valid scoped JWT token', () => {
      const payload = { userId: 'user1', scopes: ['token:refresh'] };
      const token = service.generateScopedToken(payload);
      expect(token).to.be.a('string');
      expect(token.split('.')).to.have.length(3);
    });

    it('should generate scoped token with default 1h expiry', () => {
      const payload = { userId: 'user1', scopes: ['send:mail'] };
      const token = service.generateScopedToken(payload);
      const decoded = jwt.decode(token) as Record<string, any>;
      expect(decoded.exp - decoded.iat).to.equal(3600);
    });

    it('should generate scoped token with custom expiry', () => {
      const payload = { userId: 'user1', scopes: ['send:mail'] };
      const token = service.generateScopedToken(payload, '10m');
      const decoded = jwt.decode(token) as Record<string, any>;
      expect(decoded.exp - decoded.iat).to.equal(600);
    });

    it('should use a different secret than regular tokens', () => {
      const payload = { userId: 'user1' };
      const regularToken = service.generateToken(payload);
      const scopedToken = service.generateScopedToken(payload);
      // They should be different because they use different secrets
      expect(regularToken).to.not.equal(scopedToken);
    });
  });

  describe('verifyToken', () => {
    it('should verify a valid token and return decoded payload', async () => {
      const payload = { userId: 'user1', orgId: 'org1' };
      const token = service.generateToken(payload);
      const decoded = await service.verifyToken(token);
      expect(decoded.userId).to.equal('user1');
      expect(decoded.orgId).to.equal('org1');
    });

    it('should throw UnauthorizedError for an invalid token', async () => {
      try {
        await service.verifyToken('invalid.token.here');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('should throw UnauthorizedError for an expired token', async () => {
      const payload = { userId: 'user1' };
      const token = service.generateToken(payload, '-1s'); // already expired
      const logError = sinon.stub(Logger.prototype, 'error');
      try {
        await service.verifyToken(token);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        // Why, for the one line the 401's handler writes; nothing logged here.
        expect((error as { cause?: unknown }).cause).to.be.instanceOf(jwt.TokenExpiredError);
        expect(logError.called).to.be.false;
      } finally {
        logError.restore();
      }
    });

    it('should throw UnauthorizedError for token signed with wrong secret', async () => {
      const token = jwt.sign({ userId: 'user1' }, 'wrong-secret');
      try {
        await service.verifyToken(token);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('should not verify scoped tokens as regular tokens', async () => {
      const payload = { userId: 'user1', scopes: ['token:refresh'] };
      const scopedToken = service.generateScopedToken(payload);
      try {
        await service.verifyToken(scopedToken);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });
  });

  describe('verifyUserActionToken', () => {
    const scope = 'limited:only';

    it('accepts a token signed with the user-action key that holds the scope', async () => {
      const token = jwt.sign({ userId: 'user1', scopes: [scope] }, deriveUserActionSecret(scopedJwtSecret));
      expect((await service.verifyUserActionToken(token, scope)).userId).to.equal('user1');
    });

    it('refuses one signed with the scoped secret, which a service holds, whatever its scope', async () => {
      const token = service.generateScopedToken({ userId: 'user1', scopes: [scope] });
      try {
        await service.verifyUserActionToken(token, scope);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('refuses a genuine token without the scope', async () => {
      const token = jwt.sign({ userId: 'user1', scopes: ['other:scope'] }, deriveUserActionSecret(scopedJwtSecret));
      try {
        await service.verifyUserActionToken(token, scope);
        expect.fail('Should have thrown');
      } catch (error) {
        expect((error as UnauthorizedError).message).to.equal('Invalid scope');
      }
    });
  });

  describe('verifyScopedToken', () => {
    it('should verify a valid scoped token with matching scope', async () => {
      const payload = { userId: 'user1', scopes: [TokenScopes.FETCH_CONFIG, 'send:mail'] };
      const token = service.generateScopedToken(payload);
      const decoded = await service.verifyScopedToken(token, TokenScopes.FETCH_CONFIG);
      expect(decoded.userId).to.equal('user1');
      expect(decoded.scopes).to.include(TokenScopes.FETCH_CONFIG);
    });

    it('should throw UnauthorizedError for non-matching scope', async () => {
      const payload = { userId: 'user1', scopes: ['token:refresh'] };
      const token = service.generateScopedToken(payload);
      try {
        await service.verifyScopedToken(token, 'send:mail');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal('Invalid scope');
      }
    });

    it('should throw UnauthorizedError when token has no scopes', async () => {
      const payload = { userId: 'user1' }; // no scopes field
      const token = service.generateScopedToken(payload);
      try {
        await service.verifyScopedToken(token, TokenScopes.FETCH_CONFIG);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal('Invalid scope');
      }
    });

    it('should throw UnauthorizedError for invalid scoped token', async () => {
      try {
        await service.verifyScopedToken('invalid.token.here', 'token:refresh');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('should throw UnauthorizedError for expired scoped token', async () => {
      const payload = { userId: 'user1', scopes: ['token:refresh'] };
      const token = service.generateScopedToken(payload, '-1s');
      try {
        await service.verifyScopedToken(token, 'token:refresh');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('should not verify regular tokens as scoped tokens', async () => {
      const payload = { userId: 'user1', scopes: ['token:refresh'] };
      const regularToken = service.generateToken(payload);
      try {
        await service.verifyScopedToken(regularToken, 'token:refresh');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('requires the configured audience when one is supplied', async () => {
      const token = service.generateScopedToken({
        scopes: ['agent-run:claim'],
        aud: 'pipeshub-agent-harness',
      });
      const decoded = await service.verifyScopedToken(
        token,
        'agent-run:claim',
        'pipeshub-agent-harness',
      );
      expect(decoded.aud).to.equal('pipeshub-agent-harness');

      try {
        await service.verifyScopedToken(token, 'agent-run:claim', 'another-service');
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    // The internal conversation routes (the Slack bot's) take only a scoped
    // service token. A service account's OAuth token never passes them: not
    // when signed as the OAuth service signs it, and not even signed with the
    // scoped secret, because its grant is a `scope` string, not `scopes`.
    it("refuses a service account's OAuth token on the internal conversation routes", async () => {
      const claims = {
        userId: 'the-service-account',
        orgId: 'org1',
        client_id: 'svc-system:org1',
        tokenType: 'oauth',
        scope: 'conversation:chat conversation:create',
      };
      for (const secret of [jwtSecret, scopedJwtSecret]) {
        try {
          await service.verifyScopedToken(
            jwt.sign(claims, secret),
            TokenScopes.CONVERSATION_CREATE,
          );
          expect.fail('Should have thrown');
        } catch (error) {
          expect(error).to.be.instanceOf(UnauthorizedError);
        }
      }
    });
  });
  // User-held tokens are signed with a key derived from the scoped secret so
  // services holding only the raw secret cannot accept them.
  describe('user-action key separation', () => {
    const userActionSecret = deriveUserActionSecret(scopedJwtSecret);

    const expectRejected = async (token: string, scope: string, message: string) => {
      try {
        await service.verifyScopedToken(token, scope);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect((error as UnauthorizedError).message).to.equal(message);
      }
    };

    it('should accept a derived-key token for a user-action scope', async () => {
      const token = refreshTokenJwtGenerator('user1', 'org1', scopedJwtSecret);
      const decoded = await service.verifyScopedToken(token, TokenScopes.TOKEN_REFRESH);
      expect(decoded.userId).to.equal('user1');
    });

    it('should accept a derived-key token of every user-action scope', async () => {
      for (const scope of USER_ACTION_TOKEN_SCOPES) {
        const token = jwt.sign({ userId: 'user1', scopes: [scope] }, userActionSecret, {
          expiresIn: '1h',
        });
        const decoded = await service.verifyScopedToken(token, scope);
        expect(decoded.userId, scope).to.equal('user1');
      }
    });

    it('should reject a raw-key token of every user-action scope except a session-bound refresh', async () => {
      for (const scope of USER_ACTION_TOKEN_SCOPES) {
        const token = jwt.sign({ userId: 'user1', scopes: [scope] }, scopedJwtSecret, {
          expiresIn: '1h',
        });
        await expectRejected(token, scope, 'Invalid token');
      }
    });

    it('should reject a raw-key password-reset token even when it names a session', async () => {
      const token = jwt.sign(
        { userId: 'user1', scopes: [TokenScopes.PASSWORD_RESET], sid: 's1', jti: 't1' },
        scopedJwtSecret,
        { expiresIn: '1h' },
      );
      await expectRejected(token, TokenScopes.PASSWORD_RESET, 'Invalid token');
    });

    it('should reject a raw-key refresh token that names no session', async () => {
      const token = service.generateScopedToken({
        userId: 'user1',
        orgId: 'org1',
        sst: Date.now(),
        scopes: [TokenScopes.TOKEN_REFRESH],
      });
      await expectRejected(token, TokenScopes.TOKEN_REFRESH, 'Invalid token');
    });

    it('should reject a raw-key refresh token that names only half a session', async () => {
      for (const half of [{ sid: 's1' }, { jti: 't1' }, { sid: '', jti: 't1' }, { sid: 's1', jti: 1 }]) {
        const token = service.generateScopedToken({
          userId: 'user1',
          scopes: [TokenScopes.TOKEN_REFRESH],
          ...half,
        });
        await expectRejected(token, TokenScopes.TOKEN_REFRESH, 'Invalid token');
      }
    });

    it('should leave a raw-key refresh token that names its session to the family check', async () => {
      const token = service.generateScopedToken({
        userId: 'user1',
        scopes: [TokenScopes.TOKEN_REFRESH],
        sid: 's1',
        jti: 't1',
      });
      const decoded = await service.verifyScopedToken(token, TokenScopes.TOKEN_REFRESH);
      expect(decoded).to.include({ sid: 's1', jti: 't1' });
    });

    it('should still accept a derived-key refresh token that names no session', async () => {
      const token = jwt.sign(
        { userId: 'user1', orgId: 'org1', sst: Date.now(), scopes: [TokenScopes.TOKEN_REFRESH] },
        userActionSecret,
        { expiresIn: '1h' },
      );
      const decoded = await service.verifyScopedToken(token, TokenScopes.TOKEN_REFRESH);
      expect(decoded.userId).to.equal('user1');
    });

    it('should reject a derived-key token for a service scope', async () => {
      const token = jwt.sign(
        { userId: 'user1', orgId: 'org1', scopes: [TokenScopes.FETCH_CONFIG] },
        userActionSecret,
        { expiresIn: '1h' },
      );
      await expectRejected(token, TokenScopes.FETCH_CONFIG, 'Invalid token');
    });

    it('should accept a raw-key token for a service scope', async () => {
      const token = fetchConfigJwtGenerator('user1', 'org1', scopedJwtSecret);
      const decoded = await service.verifyScopedToken(token, TokenScopes.FETCH_CONFIG);
      expect(decoded.orgId).to.equal('org1');
    });

    it('should still reject a derived-key token carrying the wrong scope', async () => {
      const token = refreshTokenJwtGenerator('user1', 'org1', scopedJwtSecret);
      await expectRejected(token, TokenScopes.PASSWORD_RESET, 'Invalid scope');
    });

    // Not logged here: the error middleware (or the socket handler) logs the 401 once, with this cause.
    const rejection = async (token: string): Promise<Error & { cause?: unknown }> => {
      try {
        await service.verifyScopedToken(token, TokenScopes.TOKEN_REFRESH)
      } catch (error) {
        return error as Error & { cause?: unknown }
      }
      throw new Error('expected a rejection')
    }

    it('should reject an expired derived-key token, with the expiry as the cause and no log line', async () => {
      const token = jwt.sign(
        { userId: 'user1', scopes: [TokenScopes.TOKEN_REFRESH] },
        userActionSecret,
        { expiresIn: '-1s' },
      );
      const logError = sinon.stub(Logger.prototype, 'error');
      try {
        await expectRejected(token, TokenScopes.TOKEN_REFRESH, 'Invalid token');
        expect((await rejection(token)).cause).to.be.instanceOf(jwt.TokenExpiredError);
        expect(logError.called).to.be.false;
      } finally {
        logError.restore();
      }
    });

    it('should give the expiry, not the signature mismatch, as the cause for an expired legacy token', async () => {
      const token = service.generateScopedToken(
        { userId: 'user1', scopes: [TokenScopes.TOKEN_REFRESH], sid: 's1', jti: 't1' },
        '-1s',
      );
      const error = await rejection(token);
      expect(error).to.be.instanceOf(UnauthorizedError);
      expect(error.cause).to.be.instanceOf(jwt.TokenExpiredError);
    });
  });

  // Verification keys are derived once in the constructor instead of letting
  // jsonwebtoken re-parse the secret on every call. Signing still passes the
  // raw string, so every test above already proves the HS256 round trip
  // survived that change. The asymmetric branch is what nothing else reaches.
  describe('PEM verification keys', () => {
    const { generateKeyPairSync } = require('node:crypto');

    const makeKeyPair = () =>
      generateKeyPairSync('rsa', {
        modulusLength: 2048,
        publicKeyEncoding: { type: 'spki', format: 'pem' },
        privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
      });

    it('should verify a token signed with the matching private key', async () => {
      const { publicKey, privateKey } = makeKeyPair();
      const pemService = new AuthTokenService(publicKey, scopedJwtSecret);
      const token = jwt.sign({ userId: 'user1' }, privateKey, {
        algorithm: 'RS256',
        expiresIn: '1h',
      });

      const decoded = await pemService.verifyToken(token);
      expect(decoded.userId).to.equal('user1');
    });

    it('should reject a token signed with a different private key', async () => {
      const { publicKey } = makeKeyPair();
      const other = makeKeyPair();
      const pemService = new AuthTokenService(publicKey, scopedJwtSecret);
      const token = jwt.sign({ userId: 'user1' }, other.privateKey, {
        algorithm: 'RS256',
        expiresIn: '1h',
      });

      try {
        await pemService.verifyToken(token);
        expect.fail('Should have thrown');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });

    it('should accept a PEM secret for scoped tokens too', async () => {
      const { publicKey, privateKey } = makeKeyPair();
      const pemService = new AuthTokenService(jwtSecret, publicKey);
      const token = jwt.sign({ userId: 'user1', scopes: ['token:refresh'] }, privateKey, {
        algorithm: 'RS256',
        expiresIn: '1h',
      });

      const decoded = await pemService.verifyScopedToken(token, 'token:refresh');
      expect(decoded.userId).to.equal('user1');
    });
  });
  // verify() rejects a falsy secret before it coerces the key, so an empty
  // secret used to fail closed. Deriving the KeyObject at construction skips
  // that check, and a token forged with an empty HMAC key then verifies.
  describe('empty secret', () => {
    const { createHmac } = require('node:crypto');

    const forgeWithEmptyKey = (payload: Record<string, unknown>) => {
      const b64 = (o: unknown) =>
        Buffer.from(JSON.stringify(o)).toString('base64url');
      const head = b64({ alg: 'HS256', typ: 'JWT' });
      const body = b64({ ...payload, exp: Math.floor(Date.now() / 1000) + 3600 });
      const sig = createHmac('sha256', Buffer.from(''))
        .update(`${head}.${body}`)
        .digest('base64url');
      return `${head}.${body}.${sig}`;
    };

    it('should refuse to construct with an empty jwt secret', () => {
      expect(() => new AuthTokenService('', scopedJwtSecret)).to.throw(
        /JWT secret is not configured/,
      );
    });

    it('should refuse to construct with an empty scoped secret', () => {
      expect(() => new AuthTokenService(jwtSecret, '')).to.throw(
        /JWT secret is not configured/,
      );
    });

    it('should not accept a token forged with an empty HMAC key', async () => {
      const forged = forgeWithEmptyKey({ userId: 'attacker', orgId: 'victim' });
      try {
        await service.verifyToken(forged);
        expect.fail('Forged token was accepted');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });
  });

  // A token's own `alg` header must not steer verification.
  describe('algorithm pinning', () => {
    it('should reject an unsigned (alg=none) token', async () => {
      const b64 = (o: unknown) =>
        Buffer.from(JSON.stringify(o)).toString('base64url');
      const unsigned =
        `${b64({ alg: 'none', typ: 'JWT' })}.${b64({ userId: 'attacker' })}.`;
      try {
        await service.verifyToken(unsigned);
        expect.fail('Unsigned token was accepted');
      } catch (error) {
        expect(error).to.be.instanceOf(UnauthorizedError);
      }
    });
  });
});
