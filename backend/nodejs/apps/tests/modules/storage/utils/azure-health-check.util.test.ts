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

describe('checkAzureBlobAccess', () => {
  afterEach(() => sinon.restore())

  it('accepts settings Azure answers for, whether or not the container exists yet', async () => {
    const exists = sinon.stub(ContainerClient.prototype, 'exists').resolves(false)

    expect(await checkAzureBlobAccess(PARAMS)).to.equal(true)
    expect(exists.calledOnce).to.equal(true)
  })

  it('refuses settings Azure refuses, and logs the status and code but never the vendor text', async () => {
    const refused = Object.assign(new Error('Server failed to authenticate the request. Account acct key AZKEY'), {
      statusCode: 403,
      code: 'AuthenticationFailed',
    })
    sinon.stub(ContainerClient.prototype, 'exists').rejects(refused)
    const warn = sinon.stub(Logger.prototype, 'warn')

    expect(await checkAzureBlobAccess(PARAMS)).to.equal(false)
    expect(warn.calledOnce).to.equal(true)
    expect(JSON.stringify(warn.firstCall.args)).to.include('AuthenticationFailed')
    expect(JSON.stringify(warn.firstCall.args)).to.not.include('AZKEY')
    expect(JSON.stringify(warn.firstCall.args)).to.not.include('failed to authenticate')
  })

  it('refuses a connection string that does not parse', async () => {
    sinon.stub(Logger.prototype, 'warn')

    expect(await checkAzureBlobAccess({ azureBlobConnectionString: 'not a connection string', containerName: 'files' })).to.equal(false)
  })
})
