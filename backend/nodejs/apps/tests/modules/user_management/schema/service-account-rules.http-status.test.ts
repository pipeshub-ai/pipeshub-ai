import 'reflect-metadata'
import { expect } from 'chai'
import http from 'http'
import { AddressInfo } from 'net'
import express from 'express'
import mongoose from 'mongoose'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import {
  assertReservedEmailDomainBelongsToServiceAccount,
  assertServiceAccountRole,
  SERVICE_ACCOUNT_ADMIN_ROLE_MESSAGE,
  SERVICE_ACCOUNT_EMAIL_DOMAIN,
  SERVICE_ACCOUNT_RESERVED_DOMAIN_MESSAGE,
} from '../../../../src/modules/user_management/constants/service-account.constants'
import { BadRequestError } from '../../../../src/libs/errors/http.errors'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context'

// The service-account rules refuse what an admin asked for (an admin role for a service account, a person on the
// reserved domain). Every route that writes a user reaches them, so the refusal is the caller's 400 with the rule's
// sentence, not the 500 "Something went wrong on PipesHub's side" a plain Error became in the error middleware.

describe('service-account rules answer a refused write as a 400, not a 500', () => {
  let server: http.Server
  let port = 0
  const reserved = `someone@${SERVICE_ACCOUNT_EMAIL_DOMAIN}`

  before(async () => {
    const app = express()
    app.use(requestContextMiddleware)
    // Each route makes the write a user route would make; the rules fire before any database call.
    app.post('/promote-service-account', async (_req, res, next) => {
      try {
        await Users.updateOne(
          { _id: new mongoose.Types.ObjectId() },
          { $set: { kind: 'service', role: 'admin' } },
        ).exec()
        res.json({})
      } catch (error) {
        next(error)
      }
    })
    app.post('/person-on-reserved-domain', async (_req, res, next) => {
      try {
        await Users.updateOne(
          { _id: new mongoose.Types.ObjectId() },
          { $set: { kind: 'human', email: reserved } },
        ).exec()
        res.json({})
      } catch (error) {
        next(error)
      }
    })
    // The PostgreSQL user repository applies the same checks through these functions.
    app.post('/pg-rule-role', (_req, res, next) => {
      try {
        assertServiceAccountRole('service', 'admin')
        res.json({})
      } catch (error) {
        next(error)
      }
    })
    app.post('/pg-rule-email', (_req, res, next) => {
      try {
        assertReservedEmailDomainBelongsToServiceAccount('human', reserved)
        res.json({})
      } catch (error) {
        next(error)
      }
    })
    app.use(ErrorMiddleware.handleError())
    server = http.createServer((req, res) => void app(req, res))
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    port = (server.address() as AddressInfo).port
  })

  after(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()))
  })

  async function post(path: string) {
    const previous = mongoose.get('bufferCommands') as boolean | undefined
    // A write the rule let through would wait on a database that is not there; fail at once instead.
    mongoose.set('bufferCommands', false)
    try {
      const response = await fetch(`http://127.0.0.1:${port}${path}`, { method: 'POST' })
      return {
        status: response.status,
        body: (await response.json()) as { error: { code: string; message: string } },
      }
    } finally {
      mongoose.set('bufferCommands', previous ?? true)
    }
  }

  const cases = [
    { path: '/promote-service-account', what: 'promoting a service account through the users model', message: SERVICE_ACCOUNT_ADMIN_ROLE_MESSAGE },
    { path: '/person-on-reserved-domain', what: 'giving a person a reserved address through the users model', message: SERVICE_ACCOUNT_RESERVED_DOMAIN_MESSAGE },
    { path: '/pg-rule-role', what: 'the admin-role rule the PostgreSQL repository runs', message: SERVICE_ACCOUNT_ADMIN_ROLE_MESSAGE },
    { path: '/pg-rule-email', what: 'the reserved-domain rule the PostgreSQL repository runs', message: SERVICE_ACCOUNT_RESERVED_DOMAIN_MESSAGE },
  ]

  for (const c of cases) {
    it(`answers 400 with the rule's sentence for ${c.what}`, async () => {
      const { status, body } = await post(c.path)

      expect(status).to.equal(400)
      expect(body.error.code).to.equal('HTTP_BAD_REQUEST')
      expect(body.error.message).to.equal(c.message)
    })
  }

  it('throws a BadRequestError from the rule functions', () => {
    expect(() => assertServiceAccountRole('service', 'admin')).to.throw(BadRequestError, SERVICE_ACCOUNT_ADMIN_ROLE_MESSAGE)
    expect(() => assertReservedEmailDomainBelongsToServiceAccount('human', reserved)).to.throw(
      BadRequestError,
      SERVICE_ACCOUNT_RESERVED_DOMAIN_MESSAGE,
    )
  })
})
