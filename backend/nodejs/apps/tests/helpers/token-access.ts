/**
 * Which tokens a route takes, read from its built router, and what the published API text says about the same
 * operation. A route is "session" when it refuses every PAT and OAuth token, otherwise it names the scopes it
 * asks for, none meaning any token.
 */
import { readFileSync } from 'fs'
import { join } from 'path'
import yaml from 'js-yaml'
import sinon from 'sinon'
import { expect } from 'chai'
import type { Router } from 'express'
import type { Container } from 'inversify'
import { requireSessionAuth } from '../../src/libs/middlewares/require-session-auth.middleware'
import { routeChains } from './session-only-routes'

export type TokenAccess = 'session' | string[]

export const standIn = (): any =>
  new Proxy(function standInFn() {}, {
    get: (_target, prop) => {
      if (prop === 'then') return undefined
      if (prop === Symbol.toPrimitive) return () => ''
      if (prop === Symbol.iterator) return undefined
      return standIn()
    },
    apply: () => standIn(),
    construct: () => standIn(),
  })

export const standInContainer = (): Container =>
  ({
    get: () => standIn(),
    getAll: () => [],
    isBound: () => true,
    getNamed: () => standIn(),
    getTagged: () => standIn(),
  }) as unknown as Container

type Guard = ((req: unknown, res: unknown, next: (error?: unknown) => void) => void) & {
  requiredScopes?: readonly string[]
}

const refusesTokens = (guard: Guard): boolean => {
  if (guard !== (requireSessionAuth as unknown) && guard.name !== 'firstPartyOnly') return false
  const next = sinon.spy()
  guard({ user: { isOAuth: true, userId: 'u', orgId: 'o' }, headers: {} }, {}, next)
  return next.firstCall?.args[0] !== undefined
}

const guardsOf = (router: Router, method: string, path: string): Guard[] => {
  const route = routeChains(router).find((r) => r.id === `${method} ${path}`)
  if (!route) throw new Error(`no route ${method} ${path}`)
  return route.handlers as Guard[]
}

/** Sends a token holding `scopes` through the route's scope and session checks. */
export function lets(router: Router, method: string, path: string, scopes: readonly string[]): boolean {
  return guardsOf(router, method, path)
    .filter((g) => g === (requireSessionAuth as unknown) || g.name === 'firstPartyOnly' || Array.isArray(g.requiredScopes))
    .every((guard) => {
      const next = sinon.spy()
      guard({ user: { isOAuth: true, userId: 'u', orgId: 'o', oauthScopes: [...scopes] }, headers: {} }, {}, next)
      return next.calledOnce && next.firstCall.args[0] === undefined
    })
}

/** Every answer a token gets agrees with `access`: with a named scope, with another one and with none. */
export function asksAsSaid(router: Router, method: string, path: string, access: TokenAccess): void {
  const ask = (scopes: string[]) => lets(router, method, path, scopes)
  if (access === 'session') {
    expect([ask(['user:write']), ask([])], 'a token got in').to.deep.equal([false, false])
    return
  }
  expect(access.map((scope) => ask([scope])), 'a named scope').to.deep.equal(access.map(() => true))
  expect([ask(['other:scope']), ask([])], 'another scope, none').to.deep.equal(access.length ? [false, false] : [true, true])
}

export function routeAccess(router: Router, method: string, path: string): TokenAccess {
  const guards = guardsOf(router, method, path)
  if (guards.some(refusesTokens)) return 'session'
  // A stand-in from the container answers every property, so only a real list counts.
  return guards.flatMap((g) => (Array.isArray(g.requiredScopes) ? [...g.requiredScopes] : []))
}

/** Keys that would reach an object's prototype instead of the object, if copied. */
const UNSAFE_KEYS = new Set(['__proto__', 'constructor', 'prototype'])

const merge = (into: any, from: any): any => {
  for (const [key, value] of Object.entries<any>(from)) {
    if (UNSAFE_KEYS.has(key)) continue
    const both = [value, into[key]].every((v) => v !== null && typeof v === 'object' && !Array.isArray(v))
    into[key] = both ? merge(into[key], value) : value
  }
  return into
}

/** The published spec, with any further fragments merged over it (paths relative to `src`). */
export function publishedSpec(...overlays: string[]): any {
  const read = (file: string): any => yaml.load(readFileSync(join(__dirname, '../../src', file), 'utf8'))
  return overlays.reduce((spec, file) => merge(spec, read(file)), read('modules/api-docs/pipeshub-openapi.yaml'))
}

/** What is wrong with the text of one operation, given what its route does. */
export function textProblems(spec: any, method: string, specPath: string, access: TokenAccess): string[] {
  const operation = spec.paths[specPath]?.[method.toLowerCase()]
  const id = `${method} ${specPath}`
  if (!operation) return [`${id}: not in the API text`]
  const security: Array<Record<string, string[]>> = operation.security ?? spec.security ?? []
  const problems: string[] = []
  // Each entry is one way in on its own: an empty one needs no sign-in, and one naming two schemes needs both.
  if (security.some((s) => Object.keys(s).length === 0)) problems.push(`${id}: offered without signing in`)
  if (security.some((s) => Object.keys(s).length > 1)) problems.push(`${id}: asks for two kinds of sign-in at once`)
  if (!security.some((s) => 'bearerAuth' in s)) problems.push(`${id}: the app's session is not named`)
  const offered = security.filter((s) => 'oauth2' in s).map((s) => s.oauth2!)
  if (access === 'session') {
    if (offered.length > 0) problems.push(`${id}: offered to tokens, which the route refuses`)
  } else if (offered.length !== 1) {
    problems.push(`${id}: a token is accepted and the text does not say so`)
  } else if (access.length === 0 ? offered[0]!.length !== 0 : offered[0]!.length !== 1 || !access.includes(offered[0]![0]!)) {
    problems.push(`${id}: names [${offered[0]!.join(', ')}], the route asks for [${access.join(' or ')}]`)
  }
  return problems
}
