import 'reflect-metadata'
import { execFileSync } from 'child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'fs'
import { createServer, Server } from 'https'
import { AddressInfo } from 'net'
import { tmpdir } from 'os'
import { join } from 'path'
import { ChainedTokenCredential, CredentialUnavailableError, WorkloadIdentityCredential } from '@azure/identity'
import type { PipelineRequest, PipelineResponse } from '@azure/core-rest-pipeline'
import { expect } from 'chai'
import sinon from 'sinon'
import { BlobServiceClient, BlockBlobClient, ContainerClient } from '@azure/storage-blob'
import { AZURE_SIGN_IN_BLOCKED_MESSAGE, checkAzureBlobAccess } from '../../../../src/modules/storage/utils/azure-health-check.util'
import * as azureIdentity from '../../../../src/modules/storage/utils/azure-identity.util'
import { Logger } from '../../../../src/libs/services/logger.service'

const PARAMS = {
  accountName: 'acct',
  accountKey: Buffer.from('not-a-real-key').toString('base64'),
  endpointProtocol: 'https',
  endpointSuffix: 'core.windows.net',
  containerName: 'files',
}

const vendorError = (message: string, statusCode: number, errorCode: string) =>
  Object.assign(new Error(message), { statusCode, code: errorCode, details: { errorCode } })

describe('checkAzureBlobAccess', () => {
  afterEach(() => sinon.restore())

  it('accepts settings Azure answers for', async () => {
    const read = sinon.stub(ContainerClient.prototype, 'getProperties').resolves({} as never)

    expect(await checkAzureBlobAccess(PARAMS)).to.equal('accepted')
    expect(read.calledOnce).to.equal(true)
  })

  it('accepts a container Azure says is not there yet (ContainerNotFound): the adapter creates it', async () => {
    sinon.stub(ContainerClient.prototype, 'getProperties').rejects(vendorError('The specified container does not exist.', 404, 'ContainerNotFound'))

    expect(await checkAzureBlobAccess(PARAMS)).to.equal('accepted')
  })

  it('refuses any other 404, which is not Azure saying the container is missing', async () => {
    sinon.stub(Logger.prototype, 'warn')
    sinon.stub(ContainerClient.prototype, 'getProperties').rejects(vendorError('Not Found', 404, 'ResourceNotFound'))

    expect(await checkAzureBlobAccess(PARAMS)).to.equal('refused')
  })

  it('refuses settings Azure refuses, and logs the status and code but never the vendor text', async () => {
    sinon.stub(ContainerClient.prototype, 'getProperties').rejects(
      vendorError('Server failed to authenticate the request. Account acct key AZKEY', 403, 'AuthenticationFailed'),
    )
    const warn = sinon.stub(Logger.prototype, 'warn')

    expect(await checkAzureBlobAccess(PARAMS)).to.equal('refused')
    expect(warn.calledOnce).to.equal(true)
    const logged = JSON.stringify(warn.firstCall.args)
    expect(logged).to.include('AuthenticationFailed').and.to.include('refused')
    expect(logged).to.not.include('AZKEY')
    expect(logged).to.not.include('failed to authenticate')
  })

  it('says unavailable, not refused, when no answer came (a timeout or a failed connection)', async () => {
    sinon.stub(Logger.prototype, 'warn')
    sinon.stub(ContainerClient.prototype, 'getProperties').rejects(Object.assign(new Error('getaddrinfo ENOTFOUND'), { code: 'ENOTFOUND' }))

    expect(await checkAzureBlobAccess(PARAMS)).to.equal('unavailable')
  })

  for (const status of [408, 429, 500, 503]) {
    it(`says unavailable, not refused, when Azure answers ${status}`, async () => {
      sinon.stub(Logger.prototype, 'warn')
      sinon.stub(ContainerClient.prototype, 'getProperties').rejects(vendorError('try later', status, 'ServerBusy'))

      expect(await checkAzureBlobAccess(PARAMS)).to.equal('unavailable')
    })
  }

  it('refuses a connection string that does not parse', async () => {
    sinon.stub(Logger.prototype, 'warn')

    expect(await checkAzureBlobAccess({ azureBlobConnectionString: 'not a connection string', containerName: 'files' })).to.equal('refused')
  })
})

describe('checkAzureBlobAccess with the server identity', () => {
  const IDENTITY = {
    authMethod: 'identity' as const,
    accountName: 'acct',
    endpointProtocol: 'https',
    endpointSuffix: 'core.windows.net',
    containerName: 'files',
  }
  let upload: sinon.SinonStub
  let remove: sinon.SinonStub
  let create: sinon.SinonStub
  let read: sinon.SinonStub
  let delegate: sinon.SinonStub

  beforeEach(() => {
    sinon.stub(Logger.prototype, 'warn')
    read = sinon.stub(ContainerClient.prototype, 'getProperties').resolves({} as never)
    create = sinon.stub(ContainerClient.prototype, 'createIfNotExists').resolves({} as never)
    upload = sinon.stub(BlockBlobClient.prototype, 'uploadData').resolves({} as never)
    remove = sinon.stub(BlockBlobClient.prototype, 'deleteIfExists').resolves({} as never)
    delegate = sinon
      .stub(BlobServiceClient.prototype, 'getUserDelegationKey')
      .resolves({} as never)
  })
  afterEach(() => sinon.restore())

  const refusedWrite = () => vendorError('This request is not authorized.', 403, 'AuthorizationPermissionMismatch')

  it('writes a blob and removes the one it wrote', async () => {
    expect(await checkAzureBlobAccess(IDENTITY)).to.equal('accepted')
    expect(upload.calledOnce).to.equal(true)
    expect(remove.calledOnce).to.equal(true)
    expect(remove.firstCall.thisValue.name).to.equal(upload.firstCall.thisValue.name)
  })

  it('refuses an identity that can read but not write (Storage Blob Data Reader)', async () => {
    upload.rejects(refusedWrite())

    expect(await checkAzureBlobAccess(IDENTITY)).to.equal('refused')
  })

  it('refuses an identity that can write but not delete', async () => {
    remove.rejects(refusedWrite())

    expect(await checkAzureBlobAccess(IDENTITY)).to.equal('refused')
  })

  it('refuses an identity that may write but not get the key links are signed with', async () => {
    delegate.rejects(refusedWrite())

    expect(await checkAzureBlobAccess(IDENTITY)).to.equal('refused')
  })

  it('sends the identity\'s token to no host but Azure\'s', async () => {
    const client = sinon.spy(azureIdentity, 'createIdentityBlobServiceClient')

    expect(await checkAzureBlobAccess({ ...IDENTITY, endpointSuffix: 'attacker.example' })).to.equal('refused')
    expect(client.called).to.equal(false)
    expect(read.called).to.equal(false)
  })

  it('creates a missing container, then writes to it', async () => {
    read.rejects(vendorError('The specified container does not exist.', 404, 'ContainerNotFound'))

    expect(await checkAzureBlobAccess(IDENTITY)).to.equal('accepted')
    expect(create.calledOnce).to.equal(true)
    expect(upload.calledAfter(create)).to.equal(true)
  })

  it('writes nothing with an account key: the key already grants everything', async () => {
    expect(await checkAzureBlobAccess(PARAMS)).to.equal('accepted')
    expect(upload.called).to.equal(false)
  })
})

// The shapes @azure/identity raises: the endpoint's real answer is a cause, or a member's cause.
describe('checkAzureBlobAccess when the identity endpoint fails', () => {
  beforeEach(() => { sinon.stub(Logger.prototype, 'warn') })
  afterEach(() => sinon.restore())

  for (const status of [429, 500, 503]) {
    it(`says unavailable when the endpoint answers ${status}`, async () => {
      sinon.stub(ContainerClient.prototype, 'getProperties').rejects(
        Object.assign(new Error('ChainedTokenCredential authentication failed.'), {
          name: 'AggregateAuthenticationError',
          errors: [
            Object.assign(new Error('ManagedIdentityCredential: Authentication failed.'), {
              name: 'CredentialUnavailableError',
              cause: Object.assign(new Error('try later'), { name: 'ServerError', status }),
            }),
          ],
        }),
      )

      expect(await checkAzureBlobAccess({ ...PARAMS, authMethod: 'identity' })).to.equal('unavailable')
    })
  }

  for (const [outcome, name, cause] of [
    ['unavailable', 'the connection fails', Object.assign(new Error('network_error'), { errorCode: 'network_error' })],
    ['noIdentity', 'there is no identity', undefined],
    ['noIdentity', 'the identity is unknown', Object.assign(new Error('Identity not found'), { status: 400 })],
  ] as const) {
    it(`says ${outcome} when ${name}`, async () => {
      sinon.stub(ContainerClient.prototype, 'getProperties').rejects(
        Object.assign(new Error('unavailable'), { name: 'CredentialUnavailableError', cause }),
      )

      expect(await checkAzureBlobAccess({ ...PARAMS, authMethod: 'identity' })).to.equal(outcome)
    })
  }
})

describe('checkAzureBlobAccess when sign-in is stopped by the network settings', () => {
  let directory: string
  let server: Server

  before(async () => {
    directory = mkdtempSync(join(tmpdir(), 'sign-in-'))
    execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=127.0.0.1',
      '-keyout', join(directory, 'key.pem'), '-out', join(directory, 'cert.pem')], { stdio: 'ignore' })
    writeFileSync(join(directory, 'token'), 'assertion')
    server = createServer(
      { key: readFileSync(join(directory, 'key.pem')), cert: readFileSync(join(directory, 'cert.pem')) },
      (_request, response) => response.end('{}'),
    )
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  })
  after(async () => {
    await new Promise((resolve) => server.close(resolve))
    rmSync(directory, { recursive: true, force: true })
  })
  beforeEach(() => { sinon.stub(Logger.prototype, 'warn') })
  afterEach(() => sinon.restore())

  const answeredBy = (status: number) =>
    azureIdentity.noteBlockedSignIn.sendRequest(
      { url: 'https://login.microsoftonline.com/t' } as PipelineRequest,
      async () => ({ status }) as PipelineResponse,
    )

  it('says so for a certificate that is not trusted', async () => {
    const credential = new ChainedTokenCredential(
      new WorkloadIdentityCredential({
        tenantId: 'tenant',
        clientId: 'client',
        tokenFilePath: join(directory, 'token'),
        authorityHost: `https://127.0.0.1:${(server.address() as AddressInfo).port}`,
        disableInstanceDiscovery: true,
        retryOptions: { maxRetries: 0 },
        additionalPolicies: [{ policy: azureIdentity.noteBlockedSignIn, position: 'perRetry' }],
      }),
      { getToken: async () => { throw new CredentialUnavailableError('no managed identity') } },
    )
    sinon.stub(ContainerClient.prototype, 'getProperties').callsFake(async () => {
      await credential.getToken('https://storage.azure.com/.default')
      return {} as never
    })

    expect(await checkAzureBlobAccess({ ...PARAMS, authMethod: 'identity' })).to.equal('signInBlocked')
    expect(AZURE_SIGN_IN_BLOCKED_MESSAGE).to.include('cannot reach Microsoft sign-in')
  })

  const tokenFailure = () => Object.assign(new Error('client_error'), { name: 'AggregateAuthenticationError' })

  it('says so for a proxy that asks for a password', async () => {
    sinon.stub(ContainerClient.prototype, 'getProperties').callsFake(async () => {
      await answeredBy(407)
      throw tokenFailure()
    })

    expect(await checkAzureBlobAccess({ ...PARAMS, authMethod: 'identity' })).to.equal('signInBlocked')
  })

  it('does not blame the network settings for a block that an earlier request met', async () => {
    await answeredBy(407)
    sinon.stub(ContainerClient.prototype, 'getProperties').rejects(tokenFailure())

    expect(await checkAzureBlobAccess({ ...PARAMS, authMethod: 'identity' })).to.equal('noIdentity')
  })
})
