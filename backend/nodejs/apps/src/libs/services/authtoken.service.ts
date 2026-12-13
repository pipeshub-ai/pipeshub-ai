// authtoken.service.ts
import { injectable } from 'inversify';
import { createPublicKey, createSecretKey, KeyObject } from 'node:crypto';
import { UnauthorizedError } from '../errors/http.errors';
import { withCause } from '../errors/base.error';
import { isUserActionScope, TokenScopes } from '../enums/token-scopes.enum';
import { deriveUserActionSecret } from '../utils/jwtKeys';
import jwt, { SignOptions } from 'jsonwebtoken';
import { Request } from 'express';
import { isMcpRelay, relayKey } from '../middlewares/mcp-relay';
import { TOKEN_CLASS, TOKEN_CLASS_CLAIM } from './token-class';
import { sessionNow } from '../utils/session-clock';

interface TokenPayload extends Record<string, any> {}

/**
 * Turn a configured secret into a KeyObject once, at construction.
 *
 * Given a raw string, jsonwebtoken's verify() calls createPublicKey() on it for
 * every single call. Our tokens are HS256 (generateToken signs without an
 * algorithm option, so jsonwebtoken defaults to HS256), which means that parse
 * can never succeed: OpenSSL tries the string as PEM/DER, fails, throws, and
 * verify() falls back to createSecretKey. Profiling the gateway under load put
 * that failed-parse path at ~20% of its total CPU.
 *
 * Passing a KeyObject skips the try/throw entirely. PEM input is still handled
 * so an asymmetric deployment keeps working.
 *
 * The empty-secret check is load-bearing, not defensive tidiness. verify()
 * rejects a falsy secret with "secret or public key must be provided" *before*
 * it coerces the key, so an empty string used to fail closed. A KeyObject is
 * always truthy, so without this guard an empty secret sails past that check
 * and every token forged with an empty HMAC key verifies successfully.
 */
/** Callers `.catch` a refused token, so a verification error must reject rather than throw. */
const settled = <T>(verify: () => T): Promise<T> =>
  new Promise((resolve) => {
    resolve(verify());
  });

export function toVerificationKey(secret: string): KeyObject {
  if (!secret) {
    throw new Error('JWT secret is not configured');
  }
  if (secret.includes('-----BEGIN')) {
    return createPublicKey(secret);
  }
  return createSecretKey(Buffer.from(secret));
}

/** Algorithms a key type can legitimately verify, so a token's own `alg`
 * header cannot steer verification onto a weaker scheme. */
export function algorithmsFor(key: KeyObject): jwt.Algorithm[] {
  return key.type === 'secret'
    ? ['HS256', 'HS384', 'HS512']
    : [
        'RS256',
        'RS384',
        'RS512',
        'ES256',
        'ES384',
        'ES512',
        'PS256',
        'PS384',
        'PS512',
      ];
}

function isSignatureMismatch(error: unknown): boolean {
  return (
    error instanceof jwt.JsonWebTokenError &&
    error.message === 'invalid signature'
  );
}

function isSessionBound(claims: TokenPayload): boolean {
  return (
    typeof claims.sid === 'string' &&
    claims.sid !== '' &&
    typeof claims.jti === 'string' &&
    claims.jti !== ''
  );
}

@injectable()
export class AuthTokenService {
  private readonly jwtSecret: string;
  private readonly scopedJwtSecret: string;
  private readonly jwtVerificationKey: KeyObject;
  private readonly scopedJwtVerificationKey: KeyObject;
  private readonly userActionVerificationKey: KeyObject;
  private readonly jwtAlgorithms: jwt.Algorithm[];
  private readonly scopedJwtAlgorithms: jwt.Algorithm[];
  private relayVerificationKey?: KeyObject;

  constructor(jwtSecret: string, scopedJwtSecret: string) {
    this.jwtSecret = jwtSecret;
    this.scopedJwtSecret = scopedJwtSecret;
    this.jwtVerificationKey = toVerificationKey(jwtSecret);
    this.scopedJwtVerificationKey = toVerificationKey(scopedJwtSecret);
    // A PEM public key has no shared secret to derive a subkey from.
    this.userActionVerificationKey =
      this.scopedJwtVerificationKey.type === 'secret'
        ? toVerificationKey(deriveUserActionSecret(scopedJwtSecret))
        : this.scopedJwtVerificationKey;
    this.jwtAlgorithms = algorithmsFor(this.jwtVerificationKey);
    this.scopedJwtAlgorithms = algorithmsFor(this.scopedJwtVerificationKey);
  }

  /** Whether `req` is an API call the /mcp handler made for one of its tool calls. */
  isMcpRelay(req: Request): boolean {
    this.relayVerificationKey ??= relayKey(this.scopedJwtSecret);
    return isMcpRelay(req, this.relayVerificationKey);
  }

  /** The claims of a regular token signed with this service's key; throws when it does not verify. */
  private verifiedRegular(token: string): TokenPayload {
    return jwt.verify(token, this.jwtVerificationKey, {
      algorithms: this.jwtAlgorithms,
    }) as TokenPayload;
  }

  async verifyToken(token: string): Promise<TokenPayload> {
    try {
      return this.verifiedRegular(token);
    } catch (error) {
      // Not logged here: the layer that answers the 401 logs it once, with this cause.
      throw withCause(new UnauthorizedError('Invalid token'), error);
    }
  }

  verifyScopedToken(
    token: string,
    scope: string,
    audience?: string,
  ): Promise<TokenPayload> {
    if (scope === TokenScopes.TOKEN_REFRESH) {
      return settled(() =>
        this.withScope(this.verifyRefreshToken(token, audience), scope),
      );
    }
    // A user-action scope verifies only with the user-action key; any other
    // scope verifies with the scoped key.
    const keys = isUserActionScope(scope)
      ? [this.userActionVerificationKey]
      : [this.scopedJwtVerificationKey];
    return settled(() =>
      this.withScope(
        this.verifyWithKeys(token, keys, this.scopedJwtAlgorithms, audience),
        scope,
      ),
    );
  }

  /**
   * A refresh token verifies with the user-action key. One signed with the
   * scoped key is a token issued before the key split, and only a session-bound
   * one (it names its family with `sid` and `jti`) is still honoured: the
   * rotation service then requires that family to be live. A session-less token
   * signed with the scoped key is refused. Remove the fallback once the longest
   * of those has expired everywhere (REFRESH_TOKEN_EXPIRY, 30d by default).
   */
  private verifyRefreshToken(token: string, audience?: string): TokenPayload {
    try {
      return this.verifyWithKeys(
        token,
        [this.userActionVerificationKey],
        this.scopedJwtAlgorithms,
        audience,
      );
    } catch (error) {
      const cause = (error as { cause?: unknown }).cause;
      if (!isSignatureMismatch(cause)) throw error;
    }
    const decoded = this.verifyWithKeys(
      token,
      [this.scopedJwtVerificationKey],
      this.scopedJwtAlgorithms,
      audience,
    );
    if (!isSessionBound(decoded)) {
      throw new UnauthorizedError('Invalid token');
    }
    return decoded;
  }

  /**
   * A token a person holds for one narrow purpose, signed with the
   * user-action key whatever its scope, so a service holding only the scoped
   * secret can never mint one.
   */
  verifyUserActionToken(token: string, scope: string): Promise<TokenPayload> {
    return settled(() =>
      this.withScope(
        this.verifyWithKeys(
          token,
          [this.userActionVerificationKey],
          this.scopedJwtAlgorithms,
        ),
        scope,
      ),
    );
  }

  private withScope(decoded: TokenPayload, scope: string): TokenPayload {
    const { scopes } = decoded;
    if (!scopes || !scopes.includes(scope)) {
      throw new UnauthorizedError('Invalid scope');
    }
    return decoded;
  }

  generateToken(
    payload: TokenPayload,
    expiresIn: SignOptions['expiresIn'] = '7d',
  ): string {
    // A session-style token starts its session now, on the shared session clock that session endings are recorded on,
    // unless the caller says it continues an earlier one (`sst`).
    return jwt.sign({ sst: sessionNow(), ...payload }, this.jwtSecret, {
      expiresIn,
    } as SignOptions);
  }

  /**
   * The run's copy of an app session token: the same claims, issue time and expiry, marked as a run's. Undefined
   * for any other bearer, and for one that does not verify, so nothing is ever minted from a forged token.
   */
  runTokenFor(bearer: string): string | undefined {
    let claims: unknown;
    try {
      claims = this.verifiedRegular(bearer);
    } catch {
      return undefined;
    }
    if (
      claims === null ||
      typeof claims !== 'object' ||
      (claims as TokenPayload)[TOKEN_CLASS_CLAIM] !== TOKEN_CLASS.session
    ) {
      return undefined;
    }
    return jwt.sign(
      { ...(claims as TokenPayload), [TOKEN_CLASS_CLAIM]: TOKEN_CLASS.run },
      this.jwtSecret,
    );
  }

  generateScopedToken(
    payload: TokenPayload,
    expiresIn: SignOptions['expiresIn'] = '1h',
  ): string {
    return jwt.sign(payload, this.scopedJwtSecret, {
      expiresIn,
    } as SignOptions);
  }

  private verifyWithKeys(
    token: string,
    keys: KeyObject[],
    algorithms: jwt.Algorithm[],
    audience?: string,
  ): TokenPayload {
    let failure: unknown;
    for (const key of keys) {
      try {
        return jwt.verify(token, key, {
          algorithms,
          ...(audience ? { audience } : {}),
        }) as TokenPayload;
      } catch (error) {
        // A signature mismatch only means "not this key"; any other error came
        // from the key that matched and says why the token was refused.
        if (failure === undefined || !isSignatureMismatch(error)) {
          failure = error;
        }
      }
    }
    throw withCause(new UnauthorizedError('Invalid token'), failure);
  }
}
