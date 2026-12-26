import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import {
  BlobServiceClient,
  ContainerClient,
  type RequestPolicy,
} from '@azure/storage-blob'
import { toHttpHeadersLike, type WebResourceLike } from '@azure/core-http-compat'
import { createHttpHeaders } from '@azure/core-rest-pipeline'
import type { TokenCredential } from '@azure/core-auth'
import AzureBlobStorageAdapter, {
  forgetVerifiedContainers,
} from '../../../../src/modules/storage/providers/azure.provider'
import * as identity from '../../../../src/modules/storage/utils/azure-identity.util'
import { StorageConfigurationError } from '../../../../src/libs/errors/storage.errors'

const IDENTITY = {
  authMethod: 'identity',
  accountName: 'myaccount',
  endpointProtocol: 'https' as const,
  endpointSuffix: 'core.windows.net',
  containerName: 'files',
}

const document = {
  azureBlob: { url: 'https://myaccount.blob.core.windows.net/files/a/b.pdf' },
} as never

const delegationKey = {
  signedObjectId: 'o',
  signedTenantId: 't',
  signedStartsOn: new Date(),
  signedExpiresOn: new Date(Date.now() + 3600_000),
  signedService: 'b',
  signedVersion: '2025-01-05',
  value: Buffer.from('delegation-key').toString('base64'),
}

describe('AzureBlobStorageAdapter with a managed identity', () => {
  let createContainer: sinon.SinonStub

  beforeEach(() => {
    forgetVerifiedContainers()
    createContainer = sinon
      .stub(ContainerClient.prototype, 'createIfNotExists')
      .resolves({} as never)
  })
  afterEach(() => { sinon.restore() })

  it('signs links with a user delegation key and reuses it', async () => {
    const getKey = sinon
      .stub(BlobServiceClient.prototype, 'getUserDelegationKey')
      .resolves(delegationKey as never)
    const adapter = new AzureBlobStorageAdapter(IDENTITY)

    const first = (await adapter.getSignedUrl(document)).data as string
    const second = (await adapter.getSignedUrl(document)).data as string

    const url = new URL(first)
    expect(url.host).to.equal('myaccount.blob.core.windows.net')
    expect(url.searchParams.get('skoid')).to.equal('o')
    expect(url.searchParams.get('sig')).to.be.a('string').and.not.equal('')
    expect(url.searchParams.get('spr')).to.equal('https')
    expect(new URL(second).searchParams.get('skoid')).to.equal('o')
    expect(getKey.calledOnce).to.equal(true)
  })

  it('asks for another delegation key once the held one has expired', async () => {
    const clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] })
    const getKey = sinon
      .stub(BlobServiceClient.prototype, 'getUserDelegationKey')
      .resolves(delegationKey as never)
    const adapter = new AzureBlobStorageAdapter(IDENTITY)

    await adapter.getSignedUrl(document)
    clock.tick(8 * 24 * 60 * 60 * 1000)
    await adapter.getSignedUrl(document)

    expect(getKey.calledTwice).to.equal(true)
  })

  it('asks for another delegation key after a refused one', async () => {
    const getKey = sinon.stub(BlobServiceClient.prototype, 'getUserDelegationKey')
    getKey.onFirstCall().rejects(new Error('denied'))
    getKey.resolves(delegationKey as never)
    const adapter = new AzureBlobStorageAdapter(IDENTITY)

    await adapter.getSignedUrl(document).then(() => expect.fail(), () => undefined)
    await adapter.getSignedUrl(document)

    expect(getKey.callCount).to.equal(2)
  })

  it('gives up on a delegation key that is never answered, and asks again for the next link', async () => {
    const getKey = sinon.stub(BlobServiceClient.prototype, 'getUserDelegationKey')
    getKey.onFirstCall().returns(new Promise(() => undefined) as never)
    getKey.resolves(delegationKey as never)
    const adapter = new AzureBlobStorageAdapter(IDENTITY)
    adapter.callDeadlineMs = 20

    await adapter.getSignedUrl(document).then(() => expect.fail(), () => undefined)
    const next = (await adapter.getSignedUrl(document)).data as string

    expect(new URL(next).searchParams.get('skoid')).to.equal('o')
    expect(getKey.firstCall.args[2]).to.have.property('abortSignal')
  })

  for (const [name, extra] of [
    ['an account key', { accountKey: 'k' }],
    ['a connection string', { azureBlobConnectionString: 'c' }],
    ['another cloud host', { endpointSuffix: 'attacker.example' }],
    ['plain http', { endpointProtocol: 'http' as const }],
    ['an account name that is a host', { accountName: 'attacker.example/x' }],
    ['an unknown method', { authMethod: 'Identity' }],
  ] as const) {
    it(`refuses ${name} and asks for no token`, () => {
      const credential = sinon.spy(identity, 'createIdentityBlobServiceClient')

      expect(() => new AzureBlobStorageAdapter({ ...IDENTITY, ...extra })).to.throw(StorageConfigurationError)
      expect(credential.called).to.equal(false)
      expect(createContainer.called).to.equal(false)
    })
  }

  it('never uses the identity when the key is missing', () => {
    const credential = sinon.spy(identity, 'createIdentityBlobServiceClient')

    expect(() => new AzureBlobStorageAdapter({ ...IDENTITY, authMethod: undefined })).to.throw(StorageConfigurationError)
    expect(credential.called).to.equal(false)
  })

  it('fetches a new token once the old one has expired', async () => {
    let issued = 0
    const credential: TokenCredential = {
      getToken: async () => ({ token: `token-${++issued}`, expiresOnTimestamp: Date.now() + 500 }),
    }
    const seen: string[] = []
    const httpClient = {
      sendRequest: async (request: WebResourceLike) => {
        seen.push(request.headers.get('authorization') ?? '')
        return { request, status: 200, headers: toHttpHeadersLike(createHttpHeaders()) }
      },
    } as unknown as RequestPolicy
    const service = identity.createIdentityBlobServiceClient(
      'https://myaccount.blob.core.windows.net',
      credential,
      { httpClient: httpClient as never },
    )

    await service.getContainerClient('files').getProperties()
    await service.getContainerClient('files').getProperties()

    expect(seen).to.deep.equal(['Bearer token-1', 'Bearer token-2'])
  })
})
