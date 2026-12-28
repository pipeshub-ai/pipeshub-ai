// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { createHash, randomBytes } from 'crypto';
import { injectable, inject } from 'inversify';
import { ICacheService } from '../../../../libs/services/cache/cacheService.interface';
import { UnauthorizedError } from '../../../../libs/errors/http.errors';

/**
 * Hands SAML sign-in tokens to the client that started the sign-in.
 *
 * The SAML assertion lands in the user's browser, so tokens never travel in a
 * link or a script-readable cookie. A browser sign-in gets a short-lived
 * one-time code in an HttpOnly cookie, scoped to the exchange route, that only
 * that browser sends back; the redirect carries no code. The desktop app's
 * sign-in runs in the system browser and gets its code by deep link. Every
 * code is bound to the PKCE challenge saved when the sign-in started, so
 * redeeming it, from the cookie or a request body, needs the verifier held by
 * the client that started it. Every code is single-use and lasts 120 s.
 */

const HANDOFF_TTL_SECONDS = 120;
const KEY_PREFIX = 'saml_desktop_handoff:';

export const DESKTOP_STATE_PREFIX = 'phd.';
const STATE_PATTERN = /^phd\.[A-Za-z0-9_-]{1,124}$/;
const CODE_CHALLENGE_PATTERN = /^[A-Za-z0-9_-]{43}$/;
const CODE_VERIFIER_PATTERN = /^[A-Za-z0-9._~-]{43,128}$/;

export interface SamlDesktopTokens {
  accessToken: string;
  refreshToken: string;
}

interface HandoffRecord extends SamlDesktopTokens {
  codeChallenge: string;
}

export function isValidDesktopState(value: unknown): value is string {
  return typeof value === 'string' && STATE_PATTERN.test(value);
}

export function isValidCodeChallenge(value: unknown): value is string {
  return typeof value === 'string' && CODE_CHALLENGE_PATTERN.test(value);
}

function s256(verifier: string): string {
  return createHash('sha256').update(verifier).digest('base64url');
}

@injectable()
export class SamlDesktopHandoffService {
  constructor(@inject('RedisService') private redisService: ICacheService) {}

  async issue(
    tokens: SamlDesktopTokens,
    codeChallenge: string,
  ): Promise<string> {
    if (!isValidCodeChallenge(codeChallenge)) {
      throw new Error(
        'A SAML sign-in code needs the PKCE challenge of the sign-in that started it',
      );
    }
    const code = randomBytes(32).toString('hex');
    const record: HandoffRecord = { ...tokens, codeChallenge };
    await this.redisService.set(`${KEY_PREFIX}${code}`, record, {
      ttl: HANDOFF_TTL_SECONDS,
    });
    return code;
  }

  /** The tokens for `code`, only with the verifier of the challenge it was issued with. */
  async redeem(
    code: string,
    codeVerifier?: string,
  ): Promise<SamlDesktopTokens> {
    // Refused before the take, so a code sent without a verifier burns nothing.
    if (
      !/^[0-9a-f]{64}$/.test(code) ||
      !codeVerifier ||
      !CODE_VERIFIER_PATTERN.test(codeVerifier)
    ) {
      throw new UnauthorizedError('Invalid or expired sign-in code');
    }
    // One step: of two redeems of a code, only one gets its record. Taken before the verifier check, so a wrong guess burns the code.
    const record = await this.redisService.take<HandoffRecord>(
      `${KEY_PREFIX}${code}`,
    );
    if (!record?.codeChallenge || s256(codeVerifier) !== record.codeChallenge) {
      throw new UnauthorizedError('Invalid or expired sign-in code');
    }
    return {
      accessToken: record.accessToken,
      refreshToken: record.refreshToken,
    };
  }
}
