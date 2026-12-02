/// <reference types="mocha" />
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { StorageService } from '../../../src/modules/storage/storage.service'
import LocalStorageAdapter from '../../../src/modules/storage/providers/local-storage.provider'
import { storageEtcdPaths } from '../../../src/modules/storage/constants/constants'

describe('StorageService', () => {
  let mockKvs: any
  let mockConfig: any
  let mockDefaultConfig: any

  beforeEach(() => {
    mockKvs = {
      get: sinon.stub(),
    }
    mockConfig = {
      mountName: 'TestMount',
      baseUrl: 'http://localhost:3000',
      accessKeyId: 'ak-123',
      secretAccessKey: 'sk-456',
      region: 'us-east-1',
      bucketName: 'my-bucket',
      azureBlobConnectionString: 'DefaultEndpointsProtocol=https;',
      accountName: 'myaccount',
      accountKey: 'mykey',
      containerName: 'mycontainer',
      endpointProtocol: 'https',
      endpointSuffix: 'core.windows.net',
    }
    mockDefaultConfig = {
      endpoint: 'http://default-endpoint:3000',
    }
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('constructor', () => {
    it('should create an instance', () => {
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      expect(service).to.exist
    })
  })

  describe('isConnected', () => {
    it('should return false before initialization', () => {
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      expect(service.isConnected()).to.be.false
    })
  })

  describe('initialize', () => {
    it('should initialize with local storage type', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 'local' }))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      await service.initialize()
      expect(service.isConnected()).to.be.true
      expect(service.getAdapter()).to.exist
    })

    it('should initialize with s3 storage type', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      await service.initialize()
      expect(service.isConnected()).to.be.true
    })

    it('should attempt azureBlob initialization and handle config error', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 'azureBlob' }))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      try {
        await service.initialize()
      } catch (err: any) {
        expect(err.message).to.include('Azure Blob Storage')
      }
    })

    it('should throw for unsupported storage type', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 'gcs' }))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      try {
        await service.initialize()
        expect.fail('should have thrown')
      } catch (err: any) {
        expect(err.message).to.include('Unsupported storage type')
      }
    })

    describe('picks local storage when no storage type is saved', () => {
      let ensureReady: sinon.SinonStub

      beforeEach(() => {
        // Only the local branch calls ensureReady; stubbing it also keeps the
        // test off the home directory.
        ensureReady = sinon.stub(LocalStorageAdapter.prototype, 'ensureReady').resolves()
      })

      const initialize = async (storageType?: string) => {
        const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig, storageType)
        await service.initialize()
        return service
      }

      const initializeError = async (service: StorageService) => {
        try {
          await service.initialize()
        } catch (e) {
          return e as Error
        }
        return expect.fail('should have thrown')
      }

      const unsetValues: Array<[string, string | null]> = [
        ['the key is missing', null],
        ['the key is an empty string', ''],
        ['the key holds an empty object', '{}'],
        ['the key holds an empty storage type', JSON.stringify({ storageType: '' })],
        ['the key holds a null storage type', JSON.stringify({ storageType: null })],
        ['the key holds the old two-layer form of an empty object', JSON.stringify('{}')],
      ]

      for (const [name, stored] of unsetValues) {
        it(`uses local storage when ${name}`, async () => {
          mockKvs.get.resolves(stored)
          const service = await initialize()
          expect(mockKvs.get.calledOnceWithExactly(storageEtcdPaths)).to.equal(true)
          expect(ensureReady.calledOnce).to.equal(true)
          expect(service.isConnected()).to.equal(true)
          expect(service.getAdapter()).to.exist
        })
      }

      it('reads the store when the caller passes an empty storage type', async () => {
        mockKvs.get.resolves(null)
        const service = await initialize('')
        expect(mockKvs.get.calledOnceWithExactly(storageEtcdPaths)).to.equal(true)
        expect(ensureReady.calledOnce).to.equal(true)
        expect(service.isConnected()).to.equal(true)
      })

      it('still uses the saved storage type when there is one', async () => {
        mockKvs.get.resolves(JSON.stringify({ storageType: 's3' }))
        const service = await initialize()
        expect(ensureReady.called).to.equal(false)
        expect(service.isConnected()).to.equal(true)
      })

      it('reads the saved storage type from the old two-layer form', async () => {
        mockKvs.get.resolves(JSON.stringify(JSON.stringify({ storageType: 's3' })))
        const service = await initialize()
        expect(ensureReady.called).to.equal(false)
        expect(service.isConnected()).to.equal(true)
      })

      it('does not read the store when the caller passes the storage type', async () => {
        await initialize('local')
        expect(mockKvs.get.called).to.equal(false)
        expect(ensureReady.calledOnce).to.equal(true)
      })

      it('refuses a saved value that is not JSON instead of using local storage', async () => {
        mockKvs.get.resolves('not json')
        const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
        expect(await initializeError(service)).to.be.instanceOf(SyntaxError)
        expect(ensureReady.called).to.equal(false)
        expect(service.isConnected()).to.equal(false)
      })

      it('still refuses a saved storage type it has no provider for', async () => {
        mockKvs.get.resolves(JSON.stringify({ storageType: 'gcp' }))
        const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
        expect((await initializeError(service)).message).to.equal('Unsupported storage type: gcp')
        expect(ensureReady.called).to.equal(false)
        expect(service.isConnected()).to.equal(false)
      })
    })

    it('should not re-initialize if already initialized', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 'local' }))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      await service.initialize()
      expect(service.isConnected()).to.be.true
      // Second call should be a no-op
      await service.initialize()
      expect(mockKvs.get.calledOnce).to.be.true
    })

    it('should throw when kvs.get fails', async () => {
      mockKvs.get.rejects(new Error('KVS down'))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      try {
        await service.initialize()
        expect.fail('should have thrown')
      } catch (err: any) {
        expect(err.message).to.equal('KVS down')
      }
      expect(service.isConnected()).to.be.false
    })
  })

  describe('disconnect', () => {
    it('should set isConnected to false', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 'local' }))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      await service.initialize()
      expect(service.isConnected()).to.be.true
      await service.disconnect()
      expect(service.isConnected()).to.be.false
    })
  })

  describe('getAdapter', () => {
    it('should return the adapter after initialization', async () => {
      mockKvs.get.resolves(JSON.stringify({ storageType: 'local' }))
      const service = new StorageService(mockKvs, mockConfig, mockDefaultConfig)
      await service.initialize()
      const adapter = service.getAdapter()
      expect(adapter).to.exist
    })
  })
})
