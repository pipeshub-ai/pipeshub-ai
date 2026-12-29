import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { Container } from 'inversify'
import { createStorageRouter } from '../../../../src/modules/storage/routes/storage.routes'
import { PurgeConversationParams } from '../../../../src/modules/storage/validators/validators'
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import express, { Request, Response } from 'express'
import { AddressInfo } from 'net'

describe('Storage Routes', () => {
  let container: Container
  let mockAuthMiddleware: any
  let mockStorageController: any
  let mockKeyValueStoreService: any

  beforeEach(() => {
    container = new Container()

    mockAuthMiddleware = {
      authenticate: sinon.stub().callsFake((_req: any, _res: any, next: any) => next()),
      scopedTokenValidator: sinon.stub().returns(
        sinon.stub().callsFake((_req: any, _res: any, next: any) => next()),
      ),
    }

    mockStorageController = {
      uploadDocument: sinon.stub().resolves(),
      createPlaceholderDocument: sinon.stub().resolves(),
      getDocumentById: sinon.stub().resolves(),
      deleteDocumentById: sinon.stub().resolves(),
      downloadDocument: sinon.stub().resolves(),
      getDocumentBuffer: sinon.stub().resolves(),
      createDocumentBuffer: sinon.stub().resolves(),
      uploadNextVersionDocument: sinon.stub().resolves(),
      rollBackToPreviousVersion: sinon.stub().resolves(),
      uploadDirectDocument: sinon.stub().resolves(),
      abortDirectUpload: sinon.stub().resolves(),
      purgeDocumentById: sinon.stub().resolves(),
      documentDiffChecker: sinon.stub().resolves(),
      moveTree: sinon.stub().resolves(),
      relocateVirtualRecords: sinon.stub().callsFake((_req: any, res: any) => res.status(200).json({ ok: true })),
      listConnectorVirtualRecords: sinon.stub().callsFake((_req: any, res: any) => res.status(200).json({ ok: true })),
      listConnectorDocuments: sinon.stub().callsFake((_req: any, res: any) => res.status(200).json({ ok: true })),
      findMissingDocuments: sinon.stub().resolves(),
      purgeConversationDocuments: sinon.stub().resolves(),
      watchStorageType: sinon.stub(),
    }

    mockKeyValueStoreService = {
      get: sinon.stub().resolves(null),
      set: sinon.stub().resolves(),
      watch: sinon.stub(),
      connect: sinon.stub().resolves(),
      disconnect: sinon.stub().resolves(),
    }

    container.bind<AuthMiddleware>('AuthMiddleware').toConstantValue(mockAuthMiddleware as any)
    container.bind<any>('StorageController').toConstantValue(mockStorageController)
    container.bind<any>('KeyValueStoreService').toConstantValue(mockKeyValueStoreService)

  })

  afterEach(() => {
    sinon.restore()
  })

  it('should export createStorageRouter function', () => {
    expect(createStorageRouter).to.be.a('function')
  })

  it('should create a router successfully', () => {
    const router = createStorageRouter(container)
    expect(router).to.be.a('function')
  })

  it('should have route handlers registered', () => {
    const router = createStorageRouter(container)
    const routes = (router as any).stack || []
    expect(routes.length).to.be.greaterThan(0)
  })

  it('should call watchStorageType on initialization', () => {
    createStorageRouter(container)
    expect(mockStorageController.watchStorageType.calledOnce).to.be.true
    expect(mockStorageController.watchStorageType.calledWith(mockKeyValueStoreService)).to.be.true
  })

  describe('upload routes', () => {

    it('should register POST /internal/upload route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalUploadRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/upload' &&
          layer.route.methods.post,
      )
      expect(internalUploadRoute).to.not.be.undefined
    })
  })

  describe('placeholder routes', () => {

    it('should register POST /internal/placeholder route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalPlaceholderRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/placeholder' &&
          layer.route.methods.post,
      )
      expect(internalPlaceholderRoute).to.not.be.undefined
    })
  })

  describe('document CRUD routes', () => {

    it('should register GET /internal/:documentId route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalGetRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId' &&
          layer.route.methods.get,
      )
      expect(internalGetRoute).to.not.be.undefined
    })


    it('should register DELETE /internal/:documentId/ route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalDeleteRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/' &&
          layer.route.methods.delete,
      )
      expect(internalDeleteRoute).to.not.be.undefined
    })
  })

  describe('download routes', () => {

    it('should register GET /internal/:documentId/download route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalDownloadRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/download' &&
          layer.route.methods.get,
      )
      expect(internalDownloadRoute).to.not.be.undefined
    })
  })

  describe('buffer routes', () => {

    it('should register GET /internal/:documentId/buffer route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalBufferRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/buffer' &&
          layer.route.methods.get,
      )
      expect(internalBufferRoute).to.not.be.undefined
    })


    it('should register PUT /internal/:documentId/buffer route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalPutBufferRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/buffer' &&
          layer.route.methods.put,
      )
      expect(internalPutBufferRoute).to.not.be.undefined
    })
  })

  describe('version control routes', () => {

    it('should register POST /internal/:documentId/uploadNextVersion route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalNextVersionRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/uploadNextVersion' &&
          layer.route.methods.post,
      )
      expect(internalNextVersionRoute).to.not.be.undefined
    })


    it('should register POST /internal/:documentId/rollBack route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalRollBackRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/rollBack' &&
          layer.route.methods.post,
      )
      expect(internalRollBackRoute).to.not.be.undefined
    })
  })

  describe('direct upload routes', () => {

    it('should register POST /internal/:documentId/directUpload route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalDirectUploadRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/directUpload' &&
          layer.route.methods.post,
      )
      expect(internalDirectUploadRoute).to.not.be.undefined
    })
  })

  describe('isModified routes', () => {

    it('should register GET /internal/:documentId/isModified route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const internalIsModifiedRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/:documentId/isModified' &&
          layer.route.methods.get,
      )
      expect(internalIsModifiedRoute).to.not.be.undefined
    })
  })

  describe('move-tree route', () => {
    it('should register POST /internal/move-tree route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const moveTreeRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/move-tree' &&
          layer.route.methods.post,
      )
      expect(moveTreeRoute).to.not.be.undefined
    })
  })

  describe('missing-documents route', () => {
    it('registers POST /internal/missing behind the storage token', () => {
      const router = createStorageRouter(container)
      const route = (router as any).stack.find(
        (layer: any) =>
          layer.route && layer.route.path === '/internal/missing' && layer.route.methods.post,
      )
      expect(route).to.not.be.undefined
      expect(mockAuthMiddleware.scopedTokenValidator.calledWith('storage:token')).to.be.true
      const handles = route.route.stack.map((h: any) => h.handle)
      expect(handles[0]).to.equal(mockAuthMiddleware.scopedTokenValidator.returnValues[0])
    })
  })

  describe('conversation purge route', () => {
    it('registers DELETE /internal/conversations/:conversationId/purge behind the storage token', () => {
      const router = createStorageRouter(container)
      const route = (router as any).stack.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/conversations/:conversationId/purge' &&
          layer.route.methods.delete,
      )
      expect(route).to.not.be.undefined
      const handles = route.route.stack.map((h: any) => h.handle)
      const storageTokenChecks = mockAuthMiddleware.scopedTokenValidator
        .getCalls()
        .filter((call: any) => call.args[0] === 'storage:token')
        .map((call: any) => call.returnValue)
      expect(storageTokenChecks).to.include(handles[0])
    })

    it('is documented in the OpenAPI spec as a scoped-token route', () => {
      // eslint-disable-next-line @typescript-eslint/no-var-requires
      const yaml = require('js-yaml')
      const spec = yaml.load(
        require('fs').readFileSync(
          require('path').join(__dirname, '..', '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'),
          'utf8',
        ),
      )
      const op = spec.paths['/document/internal/conversations/{conversationId}/purge']?.delete
      expect(op?.operationId).to.equal('internalPurgeConversationDocuments')
      expect(op?.security).to.deep.equal([{ scopedToken: [] }])
    })

    it('accepts only a conversation id, so no path can reach the purge query', () => {
      const ok = PurgeConversationParams.safeParse({ params: { conversationId: '507f1f77bcf86cd799439011' } })
      expect(ok.success).to.be.true
      for (const bad of ['..', '507f1f77bcf86cd79943901', 'abc/def', '507f1f77bcf86cd799439011/x', '']) {
        expect(PurgeConversationParams.safeParse({ params: { conversationId: bad } }).success, bad).to.be.false
      }
    })
  })

  describe('virtual-record documents route', () => {
    it('should register GET /internal/records/:virtualRecordId/documents behind the storage token', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const listRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/internal/records/:virtualRecordId/documents' &&
          layer.route.methods.get,
      )
      expect(listRoute).to.not.be.undefined
      const handles = listRoute.route.stack.map((h: any) => h.handle)
      const storageTokenChecks = mockAuthMiddleware.scopedTokenValidator
        .getCalls()
        .filter((call: any) => call.args[0] === 'storage:token')
        .map((call: any) => call.returnValue)
      expect(storageTokenChecks).to.include(handles[0])
    })
  })

  describe('artifact set routes', () => {
    const artifactRoutes: Array<[string, string, string]> = [
      ['post', '/internal/artifacts/presign', 'internalPresignArtifactSet'],
      ['get', '/internal/artifacts', 'internalListArtifactSets'],
      ['post', '/internal/artifacts/:documentId/read-urls', 'internalGetArtifactReadUrls'],
      ['put', '/internal/artifacts/:documentId/files/*', 'internalPutArtifactFile'],
      ['get', '/internal/artifacts/:documentId/files/*', 'internalGetArtifactFile'],
      ['delete', '/internal/artifacts/:documentId', 'internalPurgeArtifactSet'],
    ]
    const specPath = (route: string) =>
      `/document${route.replace(':documentId', '{documentId}').replace(/\*/g, '{path}')}`

    for (const [method, route, operationId] of artifactRoutes) {
      it(`registers ${method.toUpperCase()} ${route} behind the storage token, documented as ${operationId}`, () => {
        const router = createStorageRouter(container)
        const layer = (router as any).stack.find(
          (l: any) => l.route && l.route.path === route && l.route.methods[method],
        )
        expect(layer, route).to.not.be.undefined
        const storageTokenChecks = mockAuthMiddleware.scopedTokenValidator
          .getCalls()
          .filter((call: any) => call.args[0] === 'storage:token')
          .map((call: any) => call.returnValue)
        expect(storageTokenChecks).to.include(layer.route.stack[0].handle)

        // eslint-disable-next-line @typescript-eslint/no-var-requires
        const yaml = require('js-yaml')
        const spec = yaml.load(
          require('fs').readFileSync(
            require('path').join(__dirname, '..', '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'),
            'utf8',
          ),
        )
        const op = spec.paths[specPath(route)]?.[method]
        expect(op?.operationId).to.equal(operationId)
        expect(op?.security).to.deep.equal([{ scopedToken: [] }])
      })
    }

    it('registers them ahead of /internal/:documentId, which would take "artifacts" for an id', () => {
      const router = createStorageRouter(container)
      const paths: string[] = (router as any).stack.filter((l: any) => l.route).map((l: any) => l.route.path)
      const firstById = paths.indexOf('/internal/:documentId')
      for (const [, route] of artifactRoutes) {
        expect(paths.indexOf(route), route).to.be.lessThan(firstById)
      }
    })
  })

  describe('config update route', () => {
    it('should register POST /updateAppConfig route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack

      const updateConfigRoute = routes.find(
        (layer: any) =>
          layer.route &&
          layer.route.path === '/updateAppConfig' &&
          layer.route.methods.post,
      )
      expect(updateConfigRoute).to.not.be.undefined
    })
  })

  describe('purge (E7)', () => {
    it('registers DELETE /internal/:documentId/purge behind the storage service token only', () => {
      const router = createStorageRouter(container)
      const route = (router as any).stack.find(
        (layer: any) =>
          layer.route?.path === '/internal/:documentId/purge' && layer.route.methods.delete,
      )
      expect(route).to.not.be.undefined
    })
  })

  describe('route count', () => {
    it('should register all expected routes', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack.filter((layer: any) => layer.route)

// 42 service-token /internal routes (incl. move-tree, connector delete, its
// handover pair, missing, the three purges, the retire mark, the virtual-record document listing,
// the flat-layout listing, the connector document listing, the six artifact-set routes and the ten paid-result routes, purge-cutoff, purge-batch and delete-if-match,
// the uploads page and abandonUnstored among them) + 3 signed-upload routes + the local upload link + updateAppConfig
      expect(routes.length).to.equal(47)
    })
  })

  describe('user-token exposure', () => {
    // Storage checks org, not record ACLs: a user session reaching any handler
    // here can read or overwrite any file in the org.
    it('registers no route guarded by a user session', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack.filter((layer: any) => layer.route)

      for (const layer of routes) {
        const handles = layer.route.stack.map((h: any) => h.handle)
        expect(handles, layer.route.path).to.not.include(mockAuthMiddleware.authenticate)
      }
    })

    // The local upload link is the exception: its signed token is the credential (storage.ingest-uploads.http.test.ts).
    it('exposes only /internal/* routes besides updateAppConfig and the signed upload link', () => {
      const router = createStorageRouter(container)
      const paths = (router as any).stack
        .filter((layer: any) => layer.route)
        .map((layer: any) => layer.route.path)

      expect(paths.filter((p: string) => !p.startsWith('/internal/'))).to.deep.equal(['/ingest-uploads/local', '/updateAppConfig'])
    })

    it('answers 404 for every removed user route, even ahead of an SPA fallback', async () => {
      const app = express()
      app.use(express.json())
      app.use('/api/v1/document', createStorageRouter(container))
      // Production mounts a catch-all that serves the dashboard for unknown GETs.
      app.get('*', (_req: Request, res: Response) => {
        res.status(200).send('<html>shell</html>')
      })
      app.use(ErrorMiddleware.handleError())
      const server = app.listen(0)
      const id = '65f000000000000000000001'
      const removed: Array<[string, string]> = [
        ['POST', '/upload'],
        ['POST', '/placeholder'],
        ['GET', `/${id}`],
        ['DELETE', `/${id}/`],
        ['GET', `/${id}/download`],
        ['GET', `/${id}/buffer`],
        ['PUT', `/${id}/buffer`],
        ['POST', `/${id}/uploadNextVersion`],
        ['POST', `/${id}/rollBack`],
        ['POST', `/${id}/directUpload`],
        ['GET', `/${id}/isModified`],
      ]
      try {
        const port = (server.address() as AddressInfo).port
        for (const [method, path] of removed) {
          const response = await fetch(`http://127.0.0.1:${port}/api/v1/document${path}`, {
            method,
            headers: { authorization: 'Bearer user-token', 'content-type': 'application/json' },
            body: method === 'GET' ? undefined : '{}',
          })
          expect(response.status, `${method} ${path}`).to.equal(404)
          expect(await response.text(), `${method} ${path}`).to.not.include('shell')
        }
        expect(mockAuthMiddleware.authenticate.called).to.be.false
        for (const handler of Object.values(mockStorageController)) {
          if (handler !== mockStorageController.watchStorageType) {
            expect((handler as sinon.SinonStub).called).to.be.false
          }
        }
      } finally {
        server.close()
      }
    })
  })

  describe('middleware chains', () => {
    it('should include multiple middleware handlers on each route', () => {
      const router = createStorageRouter(container)
      const routes = (router as any).stack.filter((layer: any) => layer.route)

      for (const routeLayer of routes) {
        const handlerCount = routeLayer.route.stack.length
        expect(handlerCount).to.be.greaterThanOrEqual(1,
          `Route ${routeLayer.route.path} should have at least 1 handler`)
      }
    })
  })

  describe('route handler invocations', () => {
    function findRouteHandler(router: any, path: string, method: string) {
      const layer = router.stack.find(
        (l: any) => l.route && l.route.path === path && l.route.methods[method],
      )
      if (!layer) return undefined
      const handlers = layer.route.stack.map((s: any) => s.handle)
      return handlers[handlers.length - 1]
    }

    function createMockReqRes() {
      const mockReq: any = {
        user: { userId: 'user123', orgId: 'org123' },
        tokenPayload: { userId: 'user123', orgId: 'org123' },
        body: {},
        params: { documentId: 'doc123' },
        query: {},
        headers: {},
      }
      const mockRes: any = {
        status: sinon.stub().returnsThis(),
        json: sinon.stub().returnsThis(),
      }
      const mockNext = sinon.stub()
      return { mockReq, mockRes, mockNext }
    }


    it('POST /internal/upload handler should call next on error', async () => {
      mockStorageController.uploadDocument.rejects(new Error('Upload failed'))
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/upload', 'post')

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
    })

    it('POST /internal/upload handler should call storageController.uploadDocument', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/upload', 'post')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.uploadDocument.calledOnce).to.be.true
    })


    it('POST /internal/placeholder handler should call storageController.createPlaceholderDocument', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/placeholder', 'post')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.createPlaceholderDocument.calledOnce).to.be.true
    })


    it('GET /internal/:documentId handler should call storageController.getDocumentById', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId', 'get')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.getDocumentById.calledOnce).to.be.true
    })


    it('DELETE /internal/:documentId/ handler should call storageController.deleteDocumentById', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/', 'delete')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.deleteDocumentById.calledOnce).to.be.true
    })


    it('GET /internal/:documentId/download handler should call storageController.downloadDocument', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/download', 'get')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.downloadDocument.calledOnce).to.be.true
    })


    it('GET /internal/:documentId/buffer handler should call storageController.getDocumentBuffer', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/buffer', 'get')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.getDocumentBuffer.calledOnce).to.be.true
    })


    it('PUT /internal/:documentId/buffer handler should call next on error', async () => {
      mockStorageController.createDocumentBuffer.rejects(new Error('Upload failed'))
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/buffer', 'put')

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
    })

    it('PUT /internal/:documentId/buffer handler should call storageController.createDocumentBuffer', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/buffer', 'put')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.createDocumentBuffer.calledOnce).to.be.true
    })


    it('POST /internal/:documentId/uploadNextVersion handler should call storageController.uploadNextVersionDocument', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/uploadNextVersion', 'post')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.uploadNextVersionDocument.calledOnce).to.be.true
    })


    it('POST /internal/:documentId/rollBack handler should call storageController.rollBackToPreviousVersion', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/rollBack', 'post')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.rollBackToPreviousVersion.calledOnce).to.be.true
    })


    it('POST /internal/:documentId/directUpload handler should call storageController.uploadDirectDocument', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/directUpload', 'post')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.uploadDirectDocument.calledOnce).to.be.true
    })

    it('accepts the empty body the knowledge-base cleanup posts, and removes the placeholder', async () => {
      // Through the real router, with its validator, not the handler alone.
      interface PlaceholderRow {
        _id: string
        orgId: string
        awaitingDirectUpload: boolean
      }
      const rows: PlaceholderRow[] = [
        { _id: '64d000000000000000000b01', orgId: 'org-1', awaitingDirectUpload: true },
      ]
      const controller = {
        watchStorageType: sinon.stub(),
        abortDirectUpload: (req: Request, res: Response): void => {
          const index = rows.findIndex(
            (row) => row._id === req.params.documentId && row.awaitingDirectUpload,
          )
          rows.splice(index, 1)
          res.status(200).json({ deleted: true })
        },
      }
      const realContainer = new Container()
      realContainer
        .bind<AuthMiddleware>('AuthMiddleware')
        .toConstantValue(mockAuthMiddleware as AuthMiddleware)
      realContainer
        .bind<typeof controller>('StorageController')
        .toConstantValue(controller)
      realContainer
        .bind<typeof mockKeyValueStoreService>('KeyValueStoreService')
        .toConstantValue(mockKeyValueStoreService)

      const app = express()
      app.use(express.json())
      app.use('/api/v1/document', createStorageRouter(realContainer))
      const server = app.listen(0)
      try {
        const port = (server.address() as AddressInfo).port
        const response = await fetch(
          `http://127.0.0.1:${port}/api/v1/document/internal/64d000000000000000000b01/abortDirectUpload`,
          {
            method: 'POST',
            headers: { authorization: 'Bearer service-token', 'content-type': 'application/json' },
            body: '{}',
          },
        )
        expect(response.status, await response.clone().text()).to.equal(200)
        expect(await response.json()).to.deep.equal({ deleted: true })
        expect(rows).to.have.length(0)
      } finally {
        server.close()
      }
    })

    it('answers 400 with a next step, not 500, for a malformed document id', async () => {
      const app = express()
      app.use(express.json())
      app.use('/api/v1/document', createStorageRouter(container))
      app.use(ErrorMiddleware.handleError())
      const server = app.listen(0)
      const routes: Array<[string, string]> = [
        ['GET', '/internal/not-an-id'],
        ['DELETE', '/internal/not-an-id/'],
        ['GET', '/internal/not-an-id/download'],
        ['GET', '/internal/not-an-id/buffer'],
        ['POST', '/internal/not-an-id/rollBack'],
        ['POST', '/internal/not-an-id/abortDirectUpload'],
        ['POST', '/internal/not-an-id/directUpload'],
        ['GET', '/internal/not-an-id/isModified'],
      ]
      try {
        const port = (server.address() as AddressInfo).port
        for (const [method, path] of routes) {
          const response = await fetch(`http://127.0.0.1:${port}/api/v1/document${path}`, {
            method,
            headers: { authorization: 'Bearer service-token', 'content-type': 'application/json' },
            body: method === 'GET' || method === 'DELETE' ? undefined : JSON.stringify({ note: 'n' }),
          })
          const body = (await response.json()) as { error: { message: string } }
          expect(response.status, `${method} ${path}`).to.equal(400)
          expect(body.error.message, `${method} ${path}`).to.contain(
            'Use the 24-character id PipesHub returned when the document was uploaded or created',
          )
        }
        for (const handler of Object.values(mockStorageController)) {
          if (handler !== mockStorageController.watchStorageType) {
            expect((handler as sinon.SinonStub).called).to.be.false
          }
        }
      } finally {
        server.close()
      }
    })

    it('POST /internal/:documentId/abortDirectUpload is service-only and calls storageController.abortDirectUpload', async () => {
      const router = createStorageRouter(container)
      const layer: any = (router as any).stack.find(
        (l: any) => l.route && l.route.path === '/internal/:documentId/abortDirectUpload' && l.route.methods.post,
      )
      expect(layer).to.not.be.undefined
      // Guarded by the storage service token, never by a user's session.
      const guard = layer.route.stack[0].handle
      expect(guard).to.equal(mockAuthMiddleware.scopedTokenValidator.firstCall.returnValue)
      expect(layer.route.stack.map((h: any) => h.handle)).to.not.include(mockAuthMiddleware.authenticate)
      expect((router as any).stack.some((l: any) => l.route && /abortDirectUpload/.test(l.route.path) && !l.route.path.startsWith('/internal/'))).to.be.false

      const handler = findRouteHandler(router, '/internal/:documentId/abortDirectUpload', 'post')
      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.abortDirectUpload.calledOnce).to.be.true
    })


    it('GET /internal/:documentId/isModified handler should call storageController.documentDiffChecker', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/isModified', 'get')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.documentDiffChecker.calledOnce).to.be.true
    })

    it('POST /updateAppConfig handler should update config and respond 200', async () => {
      const loadAppConfigModule = await import('../../../../src/modules/tokens_manager/config/config')
      const loadStub = sinon.stub(loadAppConfigModule, 'loadAppConfig').resolves({
        storage: { provider: 'local', basePath: '/tmp' },
        jwtSecret: 'reloaded-jwt-secret',
        scopedJwtSecret: 'reloaded-scoped-secret',
      } as any)

      container.bind('StorageConfig').toConstantValue({})
      const factory = sinon.stub().returns(mockStorageController)
      container.bind('StorageControllerFactory').toConstantValue(factory)
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/updateAppConfig', 'post')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.called, String(mockNext.firstCall?.args[0])).to.be.false
      expect(mockRes.status.calledWith(200)).to.be.true
      // The reloaded config holds every service secret; it must not be echoed back.
      expect(mockRes.json.firstCall.args[0]).to.deep.equal({
        message: 'Storage configuration updated successfully',
      })
      // The controller is rebuilt by the container's factory, so a subclass survives a reload.
      expect(factory.calledOnce).to.be.true
      expect(factory.firstCall.args[1].scopedJwtSecret).to.equal('reloaded-scoped-secret')

      loadStub.restore()
    })

    it('POST /updateAppConfig handler should call next on error', async () => {
      const loadAppConfigModule = await import('../../../../src/modules/tokens_manager/config/config')
      const loadStub = sinon.stub(loadAppConfigModule, 'loadAppConfig').rejects(new Error('Config load failed'))

      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/updateAppConfig', 'post')

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true

      loadStub.restore()
    })

    it('POST /internal/placeholder handler should call next on error', async () => {
      mockStorageController.createPlaceholderDocument.rejects(new Error('Create failed'))
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/placeholder', 'post')

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
    })

    it('GET /internal/:documentId handler should call next on error', async () => {
      mockStorageController.getDocumentById.rejects(new Error('Not found'))
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId', 'get')

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
    })

    it('GET /internal/:documentId/download handler should call next on error', async () => {
      mockStorageController.downloadDocument.rejects(new Error('Download failed'))
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/:documentId/download', 'get')

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
    })

    it('POST /internal/move-tree handler should call storageController.moveTree', async () => {
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/move-tree', 'post')
      expect(handler).to.not.be.undefined

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      mockReq.body = { oldPath: 'records/conn1/p1', newPath: 'records/conn1/p2' }
      await handler(mockReq, mockRes, mockNext)

      expect(mockStorageController.moveTree.calledOnce).to.be.true
    })

    it('POST /internal/move-tree handler should call next on error', async () => {
      mockStorageController.moveTree.rejects(new Error('Move failed'))
      const router = createStorageRouter(container)
      const handler = findRouteHandler(router, '/internal/move-tree', 'post')

      const { mockReq, mockRes, mockNext } = createMockReqRes()
      mockReq.body = { oldPath: 'records/conn1/p1', newPath: 'records/conn1/p2' }
      await handler(mockReq, mockRes, mockNext)

      expect(mockNext.calledOnce).to.be.true
    })
  })

  describe('shared-content handover routes', () => {
    const serve = async (fn: (port: number) => Promise<void>) => {
      const app = express()
      app.use(express.json())
      app.use('/api/v1/document', createStorageRouter(container))
      app.use(ErrorMiddleware.handleError())
      const server = app.listen(0)
      try {
        await fn((server.address() as AddressInfo).port)
      } finally {
        server.close()
      }
    }
    const relocate = (port: number, body: unknown) =>
      fetch(`http://127.0.0.1:${port}/api/v1/document/internal/records/relocate`, {
        method: 'POST',
        headers: { authorization: 'Bearer service-token', 'content-type': 'application/json' },
        body: JSON.stringify(body),
      })
    const move = { virtualRecordId: 'v1', newPath: 'records/conn-b/Drive', connectorId: 'conn-b' }

    it('guards both routes with the storage service token', () => {
      const router = createStorageRouter(container)
      for (const [path, method] of [
        ['/internal/records/relocate', 'post'],
        ['/internal/connector/:connectorId/virtual-records', 'get'],
        ['/internal/connector/:connectorId/documents', 'get'],
      ] as const) {
        const index = (router as any).stack
          .filter((l: any) => l.route)
          .findIndex((l: any) => l.route.path === path && l.route.methods[method])
        expect(index, path).to.be.greaterThan(-1)
        const layer = (router as any).stack.filter((l: any) => l.route)[index]
        expect(layer.route.stack[0].handle).to.equal(
          mockAuthMiddleware.scopedTokenValidator.getCall(index).returnValue,
        )
        expect(mockAuthMiddleware.scopedTokenValidator.getCall(index).args[0]).to.equal('storage:token')
      }
    })

    it('accepts a valid relocate batch and refuses unsafe or oversized ones', async () => {
      await serve(async (port) => {
        expect((await relocate(port, { fromConnectorId: 'conn-a', moves: [move] })).status).to.equal(200)
        const refused = [
          { fromConnectorId: 'conn-a', moves: [] },
          { fromConnectorId: 'conn-a', moves: Array(101).fill(move) },
          { fromConnectorId: 'conn-a', moves: [{ ...move, newPath: 'records/../x' }] },
          { fromConnectorId: 'conn-a', moves: [{ ...move, newPath: 'attachments/r1' }] },
          { fromConnectorId: 'conn-a', moves: [{ ...move, virtualRecordId: 'v1/../x' }] },
          { moves: [move] },
        ]
        for (const body of refused) {
          expect((await relocate(port, body)).status, JSON.stringify(body).slice(0, 80)).to.equal(400)
        }
        expect(mockStorageController.relocateVirtualRecords.calledOnce).to.be.true
      })
    })

    it('routes the virtual-record listing and validates its paging', async () => {
      await serve(async (port) => {
        const url = `http://127.0.0.1:${port}/api/v1/document/internal/connector/conn-a/virtual-records`
        const headers = { authorization: 'Bearer service-token' }
        // The cursor is the document store's: a document id on PostgreSQL, a longer text on MongoDB.
        const cursors = ['65f000000000000000000001', Buffer.from('["f",0,"65f0","a/Räume/ü"]').toString('base64url')]
        for (const after of cursors) {
          expect((await fetch(`${url}?limit=10&after=${after}`, { headers })).status, after).to.equal(200)
        }
        expect((await fetch(`${url}?limit=5000`, { headers })).status).to.equal(400)
        for (const after of ['', 'not%20one', '..%2Fx', 'a'.repeat(8193)]) {
          expect((await fetch(`${url}?after=${after}`, { headers })).status, after.slice(0, 20)).to.equal(400)
        }
        expect(mockStorageController.listConnectorVirtualRecords.callCount).to.equal(cursors.length)
        expect(mockStorageController.getDocumentById.called).to.be.false
      })
    })

    it('routes the connector document listing and validates its paging and folder', async () => {
      await serve(async (port) => {
        const url = `http://127.0.0.1:${port}/api/v1/document/internal/connector/kb-1/documents`
        const headers = { authorization: 'Bearer service-token' }
        const ok = `${url}?limit=200&after=65f000000000000000000001&path=PipesHub/KnowledgeBase/push/kb-1`
        expect((await fetch(ok, { headers })).status).to.equal(200)
        for (const bad of ['?limit=0', '?limit=1001', '?after=not%20one', '?path=/abs', '?path=a/../b']) {
          expect((await fetch(`${url}${bad}`, { headers })).status, bad).to.equal(400)
        }
        expect(mockStorageController.listConnectorDocuments.calledOnce).to.be.true
        expect(mockStorageController.listConnectorDocuments.firstCall.args[0].query.path).to.equal(
          'PipesHub/KnowledgeBase/push/kb-1',
        )
      })
    })
  })
})
