import { makeOrgContext, runWithOrgContext } from '../../src/libs/context/orgContext'
import { runWithRequestContext, setContextIdentity } from '../../src/libs/context/request-context'

interface SignedIn {
  orgId?: unknown
  userId?: unknown
}

/**
 * What the auth middleware does once a token verifies: the rest of the request runs in the caller's org context, which is
 * where routes read the org from. A test authenticator that sets `req.user` calls this in place of `next()`.
 */
export function continueAs(user: SignedIn | undefined, next: () => void): void {
  if (typeof user?.orgId !== 'string' || user.orgId === '') {
    next()
    return
  }
  runWithOrgContext(
    makeOrgContext({
      orgId: user.orgId,
      userId: typeof user.userId === 'string' && user.userId !== '' ? user.userId : null,
      kind: 'user',
      source: 'jwt',
    }),
    next,
  )
}

/** A handler called directly, as the request it stands for would run it: in the org context of `req.user`. */
export function asRequestUser<T>(user: SignedIn | undefined, fn: () => T): T {
  let out!: T
  continueAs(user, () => {
    out = fn()
  })
  return out
}

/** Org of a request that names no signed-in org: such a request never reaches a route unauthenticated, so tests give it one. */
export const TEST_REQUEST_ORG = 'org-test'

/**
 * A handler called directly, as the auth middleware would run it: in the org context of `req.user`, or of TEST_REQUEST_ORG when
 * the request names no org. A token carries its ids as strings; an ObjectId a test put there reads as its string.
 */
export function inRequestOrg<H extends (req: any, res: any, next: any) => unknown>(handler: H): H {
  return ((req: any, res: any, next: any) => {
    const user = req?.user
    const org = user?.orgId == null ? '' : String(user.orgId)
    const signedIn =
      org !== ''
        ? { ...user, orgId: org, userId: user.userId == null ? user.userId : String(user.userId) }
        : { ...(user ?? {}), orgId: TEST_REQUEST_ORG }
    return asRequestUser(signedIn, () => handler(req, res, next))
  }) as H
}

/** A controller whose handler methods are called directly: each runs as `inRequestOrg` would run it. */
export function withRequestOrg<T extends object>(controller: T): T {
  return new Proxy(controller, {
    get(target, key, receiver) {
      const value = Reflect.get(target, key, receiver)
      return typeof value === 'function' ? inRequestOrg((value as (...a: unknown[]) => unknown).bind(target)) : value
    },
  })
}

/**
 * Mocha's `it` with each test body run as a request of `orgId` does: for files that call services directly, which act for
 * the org the request runs as. A file shadows the global with it: `const it = itAsOrg(ORG_ID)`.
 */
export function itAsOrg(orgId: string, userId?: string): (title: string, fn: (this: Mocha.Context) => unknown) => Mocha.Test {
  return (title, fn) =>
    globalThis.it(title, function (this: Mocha.Context) {
      return runWithRequestContext({ rootId: 'test' }, () => {
        setContextIdentity({ orgId, userId })
        return asRequestUser({ orgId, userId }, () => fn.call(this))
      })
    })
}

/**
 * A controller whose handler methods are called directly with a service-token request: each runs in the org of
 * `req.tokenPayload` (or `req.user`), as the token middleware runs it.
 */
export function withTokenOrg<T extends object>(controller: T): T {
  return new Proxy(controller, {
    get(target, key, receiver) {
      const value = Reflect.get(target, key, receiver)
      if (typeof value !== 'function') return value
      return (...args: any[]) => {
        const org = args[0]?.tokenPayload?.orgId ?? args[0]?.user?.orgId
        const call = () => (value as (...a: unknown[]) => unknown).apply(target, args)
        return org ? asRequestUser({ orgId: String(org) }, call) : call()
      }
    },
  })
}
