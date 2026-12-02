// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

/* eslint-disable @typescript-eslint/no-require-imports */
import type { NextFunction, Request, RequestHandler, Response } from 'express';

/**
 * EE's SAML sign-in uses `passport` and `@node-saml/passport-saml`. This module
 * loads them at runtime without importing their typings: `@types/passport`
 * declares a global `Express.User` and retypes `req.user`, which the shared
 * code (typed against `Record<string, any>`, and upstream never compiles with
 * passport) does not accept. The small interfaces below cover only what EE uses.
 */
export interface SamlPassport {
  use(strategy: unknown): unknown;
  initialize(): RequestHandler;
  authenticate(
    strategy: string,
    options?: Record<string, unknown>,
  ): (req: Request, res: Response, next: NextFunction) => unknown;
}

/** The SAML profile the IdP assertion yields, plus what EE tags on it. */
export interface SamlProfile {
  nameID?: string;
  email?: string;
  orgId?: string;
  /** The request this response answers, verified by node-saml; absent for an IdP-initiated sign-in. */
  inResponseTo?: string;
  [attribute: string]: unknown;
}

export type SamlVerifiedCallback = (
  err: Error | null,
  user?: Record<string, unknown>,
  info?: Record<string, unknown>,
) => void;

/** The per-request IdP settings EE hands to the strategy (all that it sets). */
export interface SamlOptions {
  entryPoint: string;
  idpCert: string;
  callbackUrl: string;
  issuer: string;
  /** `null` leaves the NameID format out of the request. */
  identifierFormat: string | null;
  wantAuthnResponseSigned: boolean;
  wantAssertionsSigned: boolean;
  disableRequestedAuthnContext: boolean;
  /** `ifPresent`: a response that names a request must answer one this server issued; an IdP-initiated one names none. */
  validateInResponseTo: 'never' | 'ifPresent' | 'always';
  /** Each assertion ID is accepted once, recorded in `cacheProvider`. */
  rejectReplayedAssertions: boolean;
  maxAssertionAgeMs: number;
  requestIdExpirationPeriodMs: number;
  cacheProvider: SamlCacheProvider;
  /** The ID of the AuthnRequest this request sends, so its PKCE record can be found again. */
  generateUniqueId?: () => string;
}

/** node-saml's CacheProvider, with the atomic steps replay protection needs. */
export interface SamlCacheProvider {
  saveAsync(
    key: string,
    value: string,
  ): Promise<{ value: string; createdAt: number } | null>;
  getAsync(key: string): Promise<string | null>;
  removeAsync(key: string | null): Promise<string | null>;
  consumeAsync(key: string): Promise<string | null>;
  saveIfAbsentAsync(
    key: string,
    value: string,
    expiresAtMs: number,
  ): Promise<boolean>;
}

export interface MultiSamlStrategyOptions {
  passReqToCallback: true;
  getSamlOptions(
    req: Request,
    done: (err: Error | null, options?: SamlOptions) => void,
  ): void;
}

export type SamlSignonVerify = (
  req: Request,
  profile: SamlProfile,
  done: SamlVerifiedCallback,
) => void | Promise<void>;

export type SamlLogoutVerify = (
  req: Request,
  profile: SamlProfile,
  done: SamlVerifiedCallback,
) => void;

// The same module instance that `import passport from 'passport'` yields, so a
// test that stubs `passport.use` / `passport.authenticate` still takes effect.
const passportModule: unknown = require('passport');
export const passport = passportModule as SamlPassport;

type MultiSamlStrategyConstructor = new (
  options: MultiSamlStrategyOptions,
  signonVerify: SamlSignonVerify,
  logoutVerify: SamlLogoutVerify,
) => unknown;

const samlModule: unknown = require('@node-saml/passport-saml');
export const MultiSamlStrategy = (
  samlModule as { MultiSamlStrategy: MultiSamlStrategyConstructor }
).MultiSamlStrategy;
