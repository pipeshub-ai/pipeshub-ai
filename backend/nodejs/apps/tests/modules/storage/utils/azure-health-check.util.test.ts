import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { ContainerClient } from '@azure/storage-blob'
import { checkAzureBlobAccess } from '../../../../src/modules/storage/utils/azure-health-check.util'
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

  it('refuses a connection string that does not parse', async () => {
    sinon.stub(Logger.prototype, 'warn')

    expect(await checkAzureBlobAccess({ azureBlobConnectionString: 'not a connection string', containerName: 'files' })).to.equal('refused')
  })
})
