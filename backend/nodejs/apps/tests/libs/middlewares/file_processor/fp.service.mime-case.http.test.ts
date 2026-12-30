// Bug-bash row C8: a .pptm/.xlsm/.docm sent with the MIME type Windows registers for it
// (`...macroEnabled.12`) was refused as "Invalid file type". Multer (busboy) lower-cases a part's
// MIME type, and the allowlist kept the registered spelling, so the case-sensitive match failed.
// End to end over a socket: real express, real multer, the routes' own allowlist.
import 'reflect-metadata'
import { once } from 'events'
import { AddressInfo } from 'net'
import express from 'express'
import { expect } from 'chai'
import sinon from 'sinon'
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware'
import { FileProcessorService } from '../../../../src/libs/middlewares/file_processor/fp.service'
import { FileProcessingType } from '../../../../src/libs/middlewares/file_processor/fp.constant'
import type { FileProcessorConfiguration } from '../../../../src/libs/middlewares/file_processor/fp.interface'
import { extensionToMimeType, getMimeType } from '../../../../src/modules/storage/mimetypes/mimetypes'
import { kbUploadAllowlist } from '../../../../src/modules/knowledge_base/constants/kb.constants'

const MACRO_TYPES: Array<[string, string]> = [
  ['pptm', 'application/vnd.ms-powerpoint.presentation.macroEnabled.12'],
  ['xlsm', 'application/vnd.ms-excel.sheet.macroEnabled.12'],
  ['docm', 'application/vnd.ms-word.document.macroEnabled.12'],
]

// One file part, its Content-Type written exactly as given (a FormData Blob would lower-case it).
function multipart(field: string, name: string, mime: string): { body: Buffer; type: string } {
  const b = 'XyZbOuNdArY'
  const head = `--${b}\r\nContent-Disposition: form-data; name="${field}"; filename="${name}"\r\nContent-Type: ${mime}\r\n\r\n`
  const zip = Buffer.from([0x50, 0x4b, 0x03, 0x04, 0x14, 0x00, 0x00, 0x00])
  return {
    body: Buffer.concat([Buffer.from(head), zip, Buffer.from(`\r\n--${b}--\r\n`)]),
    type: `multipart/form-data; boundary=${b}`,
  }
}

async function serve(config: FileProcessorConfiguration): Promise<{ url: string; close: () => void }> {
  const app = express()
  app.post('/up', ...new FileProcessorService(config).getMiddleware(), (req, res) => {
    const one = req.body.fileBuffer
    const many = req.body.fileBuffers as Array<{ mimetype: string }> | undefined
    res.json({ mimetype: one?.mimetype ?? many?.[0]?.mimetype ?? null, rejected: req.body.rejectedFiles ?? [] })
  })
  app.use(ErrorMiddleware.handleError())
  const server = app.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const { port } = server.address() as AddressInfo
  return { url: `http://127.0.0.1:${port}/up`, close: () => server.close() }
}

async function post(url: string, part: { body: Buffer; type: string }): Promise<{ status: number; body: any }> {
  const r = await fetch(url, { method: 'POST', body: part.body, headers: { 'content-type': part.type } })
  return { status: r.status, body: await r.json() }
}

describe('upload MIME types match whatever their case (C8)', () => {
  let originalLogger: unknown
  beforeEach(() => {
    originalLogger = (ErrorMiddleware as any).logger
    ;(ErrorMiddleware as any).logger = { error: sinon.stub(), warn: sinon.stub(), info: sinon.stub(), debug: sinon.stub() }
  })
  afterEach(() => {
    ;(ErrorMiddleware as any).logger = originalLogger
  })

  describe('the storage upload routes (MIME allowlist, no extension list)', () => {
    let srv: { url: string; close: () => void }
    before(async () => {
      // As storage.routes.ts builds its upload, uploadNextVersion and buffer routes.
      srv = await serve({
        fieldName: 'file',
        allowedMimeTypes: Object.values(extensionToMimeType),
        maxFilesAllowed: 1,
        isMultipleFilesAllowed: false,
        processingType: FileProcessingType.BUFFER,
        maxFileSize: 1024 * 1024,
        strictFileUpload: true,
      })
    })
    after(() => srv.close())

    for (const [ext, mime] of MACRO_TYPES) {
      it(`accepts a .${ext} sent as ${mime} and keeps the registered spelling`, async () => {
        const r = await post(srv.url, multipart('file', `deck.${ext}`, mime))
        expect(r.status).to.equal(200)
        expect(r.body.mimetype).to.equal(mime)
      })
    }

    it('still refuses a type that is not on the list', async () => {
      const r = await post(srv.url, multipart('file', 'notes.xyz', 'application/x-not-a-listed-type'))
      expect(r.status).to.equal(400)
    })
  })

  describe('the collection upload route (extension allowlist, partial upload)', () => {
    let srv: { url: string; close: () => void }
    before(async () => {
      // As kb.routes.ts builds POST /:kbId/upload.
      srv = await serve({
        fieldName: 'files',
        ...kbUploadAllowlist(extensionToMimeType),
        maxFilesAllowed: 10,
        isMultipleFilesAllowed: true,
        processingType: FileProcessingType.BUFFER,
        maxFileSize: 1024 * 1024,
        strictFileUpload: true,
        partialUpload: true,
        resolveMimeType: (e: string) => getMimeType(e),
      })
    })
    after(() => srv.close())

    for (const [ext, mime] of MACRO_TYPES) {
      it(`hands a .${ext} on with the registered spelling`, async () => {
        const r = await post(srv.url, multipart('files', `deck.${ext}`, mime))
        expect(r.status).to.equal(200)
        expect(r.body.rejected).to.deep.equal([])
        expect(r.body.mimetype).to.equal(mime)
      })
    }
  })
})
