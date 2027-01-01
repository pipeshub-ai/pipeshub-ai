import type { Router } from 'express'
import sinon from 'sinon'
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { Logger } from '../../../../src/libs/services/logger.service'
import { FakeSSEResponse } from '../controller/chat-test-harness'

export interface InvokeRouteOptions {
  method: string
  /** Path inside the router, with an optional query string. */
  url: string
  user?: Record<string, unknown>
  body?: unknown
  headers?: Record<string, string>
  /** Extra request fields, for example a `tokenPayload` on internal routes. */
  request?: Record<string, unknown>
  /**
   * Leaves the error middleware its log lines, for a test that captures them (`captureLogRecords`). A request the
   * middleware can log has `params`.
   */
  keepErrorLines?: true
}

export interface RouteOutcome {
  status: number | undefined
  /** The JSON the client would receive, including the error envelope. */
  body: unknown
  /** What the route passed to `next(err)`, before the error middleware turned it into `body`. */
  error: (Error & { statusCode?: number; code?: string }) | undefined
  res: FakeSSEResponse
}

type Handle = (req: unknown, res: unknown, next: (err?: unknown) => void) => void

/**
 * Sends one request through `router.handle` as Express would: real route
 * matching, middleware and handler, a `FakeSSEResponse`, and the production
 * error middleware. There is no supertest in this package. Resolves when the
 * response ends or the router hands back an error (or falls through).
 */
export function invokeRoute(router: Router, options: InvokeRouteOptions): Promise<RouteOutcome> {
  return new Promise((resolve) => {
    const res = new FakeSSEResponse()
    let settled = false
    const finish = (error?: unknown): void => {
      if (settled) return
      settled = true
      resolve({
        status: res.statusCode,
        body: res.jsonBody,
        error: error as RouteOutcome['error'],
        res,
      })
    }
    void res.ended.then(() => finish())

    const [path, search = ''] = options.url.split('?')
    const query = Object.fromEntries(new URLSearchParams(search))
    const request: Record<string, unknown> = {
      method: options.method.toUpperCase(),
      url: options.url,
      originalUrl: options.url,
      baseUrl: '',
      path,
      headers: { authorization: 'Bearer token', ...options.headers },
      header: (name: string) => (request['headers'] as Record<string, string>)[name.toLowerCase()],
      body: options.body ?? {},
      query,
      context: { requestId: 'req-route-invoker' },
      on: () => request,
      ...(options.user !== undefined && { user: options.user }),
      ...options.request,
    }

    const done = (err?: unknown): void => {
      if (err === undefined) {
        finish()
        return
      }
      // Restoring by assignment would leave own properties on the shared logger that shadow later prototype stubs.
      const logger = Logger.getInstance()
      const quiet = options.keepErrorLines === true ? [] : [sinon.stub(logger, 'error'), sinon.stub(logger, 'warn')]
      try {
        ErrorMiddleware.handleError()(err as Error, request as never, res as never, () => undefined)
      } finally {
        quiet.forEach((stub) => stub.restore())
      }
      finish(err)
    }
    const handle = (): void => (router as unknown as { handle: Handle }).handle(request, res, done)
    // Bind the caller's org for the rest of the request, as the auth middleware does (a scoped token's org for an internal route).
    type Signed = { orgId?: { toString(): string }; userId?: { toString(): string } }
    const user = (options.user ?? (options.request?.tokenPayload as Signed | undefined)) as Signed | undefined
    if (user?.orgId) {
      runWithOrgContext(
        makeOrgContext({
          orgId: user.orgId.toString(),
          userId: user.userId ? user.userId.toString() : null,
          kind: 'user',
          source: 'jwt',
        }),
        handle,
      )
    } else {
      handle()
    }
  })
}
