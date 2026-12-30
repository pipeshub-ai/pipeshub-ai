import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { FileProcessorService } from '../../../../src/libs/middlewares/file_processor/fp.service'
import { FileProcessorConfiguration } from '../../../../src/libs/middlewares/file_processor/fp.interface'
import {
  FileProcessingType,
  FileRejectionReason,
} from '../../../../src/libs/middlewares/file_processor/fp.constant'
import { extensionToMimeType } from '../../../../src/modules/storage/mimetypes/mimetypes'
import { Logger } from '../../../../src/libs/services/logger.service'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function createMockRequest(overrides: Record<string, any> = {}): any {
  return {
    headers: { 'content-type': 'multipart/form-data' },
    body: {},
    params: {},
    query: {},
    path: '/test',
    method: 'POST',
    ip: '127.0.0.1',
    get: sinon.stub(),
    file: undefined,
    files: undefined,
    ...overrides,
  }
}

function createMockResponse(): any {
  const res: any = {
    status: sinon.stub(),
    json: sinon.stub(),
    send: sinon.stub(),
    setHeader: sinon.stub(),
    headersSent: false,
  }
  res.status.returns(res)
  res.json.returns(res)
  res.send.returns(res)
  res.setHeader.returns(res)
  return res
}

function createMockNext(): sinon.SinonStub {
  return sinon.stub()
}

const ONE_MB = 1024 * 1024

function createPartialConfig(
  overrides: Partial<FileProcessorConfiguration> = {},
): FileProcessorConfiguration {
  return {
    fieldName: 'files',
    maxFileSize: ONE_MB,
    // Include a generic MIME so we can prove an allowed-but-generic MIME does
    // NOT smuggle in an unsupported-extension file (the `.DS_Store` leak).
    allowedMimeTypes: ['application/pdf', 'text/plain', 'application/octet-stream'],
    allowedExtensions: ['pdf', 'txt'],
    maxFilesAllowed: 100,
    isMultipleFilesAllowed: true,
    processingType: FileProcessingType.BUFFER,
    strictFileUpload: true,
    partialUpload: true,
    ...overrides,
  }
}

// A file in its post-metadata state (filePath set, as it is by the time
// processBufferFiles runs in the real middleware chain).
function makeFile(
  originalname: string,
  filePath: string,
  size: number,
  mimetype = 'application/pdf',
): any {
  return {
    buffer: Buffer.alloc(Math.min(size, 16), '%PDF-'),
    originalname,
    mimetype,
    size,
    filePath,
  }
}

function namesOf(rejected: any[]): string[] {
  return rejected.map((r) => r.filePath)
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('FileProcessorService - partial upload type & size rejection', () => {
  beforeEach(() => {
    const loggerInstance = Logger.getInstance()
    sinon.stub(loggerInstance, 'error')
    sinon.stub(loggerInstance, 'warn')
    sinon.stub(loggerInstance, 'debug')
    sinon.stub(loggerInstance, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  it('rejects an unsupported extension with a stable reason code and keeps valid files', () => {
    const service = new FileProcessorService(createPartialConfig())
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [
        makeFile('ok.pdf', 'KB/ok.pdf', 10),
        makeFile('bad.exe', 'KB/bad.exe', 10, 'application/octet-stream'),
      ],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(next.calledOnce).to.equal(true)
    expect(next.firstCall.args).to.have.length(0) // batch not aborted

    expect(req.body.fileBuffers).to.have.length(1)
    expect(req.body.fileBuffers[0].originalname).to.equal('ok.pdf')

    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.rejectedFiles[0].originalname).to.equal('bad.exe')
    expect(req.body.rejectedFiles[0].reason).to.equal(
      FileRejectionReason.UNSUPPORTED_TYPE,
    )
  })

  it('does NOT let an allowed-but-generic MIME smuggle in an unsupported extension (.DS_Store leak)', () => {
    const service = new FileProcessorService(createPartialConfig())
    const handler = service.processFiles()

    // `.DS_Store`: browser reports a generic MIME that is technically in the
    // allowed set, but the extension is not supported — must be rejected.
    const req = createMockRequest({
      files: [makeFile('.DS_Store', 'KB/.DS_Store', 100, 'application/octet-stream')],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(0)
    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.rejectedFiles[0].reason).to.equal(
      FileRejectionReason.UNSUPPORTED_TYPE,
    )
  })

  it('keeps duplicate unsupported filenames distinct by their resolved filePath', () => {
    const service = new FileProcessorService(createPartialConfig())
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [
        makeFile('.DS_Store', 'KB/.DS_Store', 10, 'application/octet-stream'),
        makeFile('.DS_Store', 'KB/Offers/.DS_Store', 10, 'application/octet-stream'),
        makeFile('a.pdf', 'KB/a.pdf', 10),
      ],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(1)
    expect(req.body.rejectedFiles).to.have.length(2)
    // The two rejections carry their full, distinct paths (so the client can
    // map each failure back to the right row).
    expect(namesOf(req.body.rejectedFiles)).to.deep.equal([
      'KB/.DS_Store',
      'KB/Offers/.DS_Store',
    ])
  })

  it('reports type and size failures together with the correct reason for each', () => {
    const service = new FileProcessorService(createPartialConfig())
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [
        makeFile('bad.exe', 'KB/bad.exe', 10, 'application/octet-stream'),
        makeFile('huge.pdf', 'KB/huge.pdf', 2 * ONE_MB),
        makeFile('ok.txt', 'KB/ok.txt', 10, 'text/plain'),
      ],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(1)
    expect(req.body.fileBuffers[0].originalname).to.equal('ok.txt')

    const byPath = Object.fromEntries(
      req.body.rejectedFiles.map((r: any) => [r.filePath, r.reason]),
    )
    expect(byPath['KB/bad.exe']).to.equal(FileRejectionReason.UNSUPPORTED_TYPE)
    expect(byPath['KB/huge.pdf']).to.equal(
      FileRejectionReason.EXCEEDS_SIZE_LIMIT,
    )
  })

  it('reports no rejections for an all-valid batch', () => {
    const service = new FileProcessorService(createPartialConfig())
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [
        makeFile('a.pdf', 'KB/a.pdf', 10),
        makeFile('b.txt', 'KB/b.txt', 20, 'text/plain'),
      ],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(2)
    expect(req.body.rejectedFiles).to.have.length(0)
  })
})

// ---------------------------------------------------------------------------
// effectiveMimeType, rejectionMessage, and partial-upload edge case coverage
// ---------------------------------------------------------------------------

describe('FileProcessorService - effectiveMimeType and resolveMimeType', () => {
  beforeEach(() => {
    const loggerInstance = Logger.getInstance()
    sinon.stub(loggerInstance, 'error')
    sinon.stub(loggerInstance, 'warn')
    sinon.stub(loggerInstance, 'debug')
    sinon.stub(loggerInstance, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  it('uses resolveMimeType when browser MIME is not in the allowed list', () => {
    const service = new FileProcessorService(createPartialConfig({
      allowedMimeTypes: ['application/pdf', 'text/markdown'],
      allowedExtensions: ['pdf', 'md'],
      resolveMimeType: (ext: string) => {
        if (ext === 'md') return 'text/markdown'
        return null
      },
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('notes.md', 'KB/notes.md', 10, 'application/octet-stream')],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(1)
    expect(req.body.fileBuffers[0].mimetype).to.equal('text/markdown')
  })

  it('falls back to browser MIME when resolveMimeType returns null', () => {
    const service = new FileProcessorService(createPartialConfig({
      allowedMimeTypes: ['application/pdf', 'text/plain', 'application/octet-stream'],
      allowedExtensions: ['pdf', 'txt', 'xyz'],
      resolveMimeType: () => null,
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('data.xyz', 'KB/data.xyz', 10, 'application/octet-stream')],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(1)
    expect(req.body.fileBuffers[0].mimetype).to.equal('application/octet-stream')
  })

  it('uses browser MIME directly when it is in the allowed list', () => {
    const service = new FileProcessorService(createPartialConfig({
      resolveMimeType: () => 'text/plain',
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('a.pdf', 'KB/a.pdf', 10, 'application/pdf')],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers[0].mimetype).to.equal('application/pdf')
  })

  it('falls back to browser MIME when no resolveMimeType is configured', () => {
    const service = new FileProcessorService(createPartialConfig({
      allowedMimeTypes: ['application/pdf', 'text/csv'],
      allowedExtensions: ['pdf', 'csv'],
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('data.csv', 'KB/data.csv', 10, '')],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(1)
    expect(req.body.fileBuffers[0].mimetype).to.equal('')
  })
})

describe('FileProcessorService - isAllowedType MIME fallback', () => {
  beforeEach(() => {
    const loggerInstance = Logger.getInstance()
    sinon.stub(loggerInstance, 'error')
    sinon.stub(loggerInstance, 'warn')
    sinon.stub(loggerInstance, 'debug')
    sinon.stub(loggerInstance, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  it('falls back to MIME type check when no extension allowlist is configured', () => {
    const service = new FileProcessorService(createPartialConfig({
      allowedExtensions: undefined,
      allowedMimeTypes: ['application/pdf', 'text/plain'],
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [
        makeFile('a.pdf', 'KB/a.pdf', 10, 'application/pdf'),
        makeFile('b.exe', 'KB/b.exe', 10, 'application/x-msdownload'),
      ],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(1)
    expect(req.body.fileBuffers[0].originalname).to.equal('a.pdf')
    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.rejectedFiles[0].reason).to.equal(FileRejectionReason.UNSUPPORTED_TYPE)
  })

  it('falls back to MIME check when extension allowlist is empty array', () => {
    const service = new FileProcessorService(createPartialConfig({
      allowedExtensions: [],
      allowedMimeTypes: ['text/plain'],
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('readme.txt', 'KB/readme.txt', 5, 'text/plain')],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffers).to.have.length(1)
  })
})

describe('FileProcessorService - partial upload with all files rejected', () => {
  beforeEach(() => {
    const loggerInstance = Logger.getInstance()
    sinon.stub(loggerInstance, 'error')
    sinon.stub(loggerInstance, 'warn')
    sinon.stub(loggerInstance, 'debug')
    sinon.stub(loggerInstance, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  it('sets empty fileBuffers and populates rejectedFiles when all files are rejected', () => {
    const service = new FileProcessorService(createPartialConfig({
      strictFileUpload: true,
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [
        makeFile('a.exe', 'KB/a.exe', 10, 'application/octet-stream'),
        makeFile('b.bat', 'KB/b.bat', 10, 'application/octet-stream'),
      ],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(next.calledOnce).to.equal(true)
    expect(next.firstCall.args).to.have.length(0)
    expect(req.body.fileBuffers).to.have.length(0)
    expect(req.body.rejectedFiles).to.have.length(2)
  })

  it('handles no files with partial upload and rejections on __fpRejectedFiles', () => {
    const service = new FileProcessorService(createPartialConfig({
      strictFileUpload: true,
    }))
    const handler = service.processFiles()

    const req = createMockRequest({ files: [] })
    ;(req as any).__fpRejectedFiles = [
      {
        originalname: 'bad.exe',
        filePath: 'KB/bad.exe',
        size: 10,
        mimetype: 'application/octet-stream',
        reason: FileRejectionReason.UNSUPPORTED_TYPE,
        error: 'Unsupported file type ".exe"',
      },
    ]
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(next.calledOnce).to.equal(true)
    expect(next.firstCall.args).to.have.length(0)
    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.fileBuffers).to.have.length(0)
  })
})

describe('FileProcessorService - rejectionMessage edge cases', () => {
  beforeEach(() => {
    const loggerInstance = Logger.getInstance()
    sinon.stub(loggerInstance, 'error')
    sinon.stub(loggerInstance, 'warn')
    sinon.stub(loggerInstance, 'debug')
    sinon.stub(loggerInstance, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  it('reports "Unsupported file type" without extension for dotfiles', () => {
    const service = new FileProcessorService(createPartialConfig())
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('.hidden', 'KB/.hidden', 10, 'application/octet-stream')],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.rejectedFiles[0].error).to.equal(
      "PipesHub can't read this type of file. Convert it to a supported format such as PDF, DOCX or TXT and upload it again.",
    )
  })

  it('rejects a file with no bytes as EMPTY_FILE when asked to, and keeps the others', () => {
    const service = new FileProcessorService(createPartialConfig({ rejectEmptyFiles: true }))
    const req = createMockRequest({
      files: [makeFile('ok.pdf', 'KB/ok.pdf', 10), makeFile('empty.txt', 'KB/empty.txt', 0, 'text/plain')],
    })
    const next = createMockNext()

    void service.processFiles()(req, createMockResponse(), next)

    expect(next.firstCall.args).to.have.length(0)
    expect(req.body.fileBuffers.map((f: any) => f.originalname)).to.deep.equal(['ok.pdf'])
    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.rejectedFiles[0].reason).to.equal(FileRejectionReason.EMPTY_FILE)
    expect(req.body.rejectedFiles[0].error).to.equal(
      'This file is empty. Add some content to it and upload it again.',
    )
  })

  it('keeps accepting a file with no bytes when the route did not ask to reject them', () => {
    const service = new FileProcessorService(createPartialConfig())
    const req = createMockRequest({ files: [makeFile('empty.txt', 'KB/empty.txt', 0, 'text/plain')] })

    void service.processFiles()(req, createMockResponse(), createMockNext())

    expect(req.body.rejectedFiles).to.have.length(0)
    expect(req.body.fileBuffers).to.have.length(1)
  })

  it('reports EXCEEDS_SIZE_LIMIT with correct MB in the message', () => {
    const service = new FileProcessorService(createPartialConfig({
      maxFileSize: 5 * ONE_MB,
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('huge.pdf', 'KB/huge.pdf', 6 * ONE_MB)],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.rejectedFiles[0].error).to.equal(
      'This file is larger than the 5 MB limit. Make it smaller or split it, then upload it again.',
    )
  })

  it('uses originalname as fallback when filePath is not set on file', () => {
    const service = new FileProcessorService(createPartialConfig())
    const handler = service.processFiles()

    const file = {
      buffer: Buffer.alloc(16),
      originalname: 'bad.exe',
      mimetype: 'application/octet-stream',
      size: 10,
    }
    const req = createMockRequest({ files: [file] })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.rejectedFiles).to.have.length(1)
    expect(req.body.rejectedFiles[0].filePath).to.equal('bad.exe')
  })
})

describe('FileProcessorService - single file buffer in partial mode', () => {
  beforeEach(() => {
    const loggerInstance = Logger.getInstance()
    sinon.stub(loggerInstance, 'error')
    sinon.stub(loggerInstance, 'warn')
    sinon.stub(loggerInstance, 'debug')
    sinon.stub(loggerInstance, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  it('sets fileBuffer (not fileBuffers) when isMultipleFilesAllowed is false in partial mode', () => {
    const service = new FileProcessorService(createPartialConfig({
      isMultipleFilesAllowed: false,
    }))
    const handler = service.processFiles()

    const req = createMockRequest({
      files: [makeFile('a.pdf', 'KB/a.pdf', 10)],
    })
    const res = createMockResponse()
    const next = createMockNext()

    handler(req, res, next)

    expect(req.body.fileBuffer).to.exist
    expect(req.body.fileBuffer.originalname).to.equal('a.pdf')
    expect(req.body.rejectedFiles).to.have.length(0)
  })
})

describe('FileProcessorService - uploadErrorMessage', () => {
  const service = new FileProcessorService(createPartialConfig({ maxFileSize: 5 * ONE_MB, maxFilesAllowed: 20 }))

  it('turns multer limits into what to do next, with the real limits', () => {
    expect(service.uploadErrorMessage({ code: 'LIMIT_FILE_SIZE', message: 'File too large' })).to.equal(
      'One of the files is larger than the 5 MB limit. Remove it or make it smaller, then upload again.',
    )
    expect(service.uploadErrorMessage({ code: 'LIMIT_FILE_COUNT', message: 'Too many files' })).to.equal(
      'You can upload up to 20 files at a time. Upload the rest in another batch.',
    )
    expect(service.uploadErrorMessage({ code: 'LIMIT_UNEXPECTED_FILE', message: 'Unexpected field' })).to.equal(
      "The files weren't sent the way this page expects. Refresh the page and try again.",
    )
  })

  it('speaks of one file when the route takes a single file', () => {
    const single = new FileProcessorService(createPartialConfig({ maxFileSize: 5 * ONE_MB, maxFilesAllowed: 1 }))
    expect(single.uploadErrorMessage({ code: 'LIMIT_FILE_SIZE', message: 'File too large' })).to.equal(
      'This file is larger than the 5 MB limit. Make it smaller or split it, then upload it again.',
    )
  })

  it('never shows the library text for anything else', () => {
    expect(service.uploadErrorMessage({ message: 'Unexpected end of form' })).to.equal(
      "The upload didn't complete. Check your connection and try again.",
    )
    expect(service.uploadErrorMessage(undefined)).to.equal(
      "The upload didn't complete. Check your connection and try again.",
    )
  })
})

describe('FileProcessorService - partial upload content signature check', () => {
  beforeEach(() => {
    sinon.stub(Logger.prototype, 'error')
    sinon.stub(Logger.prototype, 'warn')
    sinon.stub(Logger.prototype, 'debug')
    sinon.stub(Logger.prototype, 'info')
  })

  afterEach(() => {
    sinon.restore()
  })

  const MIMES: Record<string, string> = {
    xls: 'application/vnd.ms-excel',
    png: 'image/png',
    jpg: 'image/jpeg',
    gif: 'image/gif',
    webp: 'image/webp',
    pdf: 'application/pdf',
    docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    txt: 'text/plain',
    csv: 'text/csv',
  }
  const PHP = Buffer.from('<?php system($_GET["c"]); ?>')
  const file = (name: string, buffer: Buffer, mimetype: string): any => ({
    buffer,
    originalname: name,
    mimetype,
    size: buffer.length,
    filePath: `KB/${name}`,
  })
  const run = (files: any[], checkContent = true): any => {
    const service = new FileProcessorService(createPartialConfig({
      allowedExtensions: Object.keys(MIMES),
      allowedMimeTypes: Object.values(MIMES),
      resolveMimeType: (ext: string) => MIMES[ext],
      checkContent,
    }))
    const req = createMockRequest({ files })
    const next = createMockNext()
    void service.processFiles()(req, createMockResponse(), next)
    expect(next.firstCall.args).to.have.length(0)
    return req
  }

  it('checks a macro-enabled or template Office file like the plain one', () => {
    const service = new FileProcessorService(createPartialConfig({
      allowedExtensions: Object.keys(extensionToMimeType),
      allowedMimeTypes: Object.values(extensionToMimeType),
      resolveMimeType: (ext: string) => extensionToMimeType[ext],
      checkContent: true,
    }))
    const zip = Buffer.from('504b030414000600', 'hex')
    const withPassword = Buffer.concat([
      Buffer.from('d0cf11e0a1b11ae1', 'hex'),
      Buffer.from('EncryptedPackage', 'utf16le'),
    ])
    for (const ext of ['pptm', 'xlsm', 'docm', 'potx', 'dotx']) {
      const type = extensionToMimeType[ext] as string
      const files = [
        file(`good.${ext}`, zip, type.toLowerCase()),
        // indexing tells the person that it needs the password
        file(`locked.${ext}`, withPassword, type.toLowerCase()),
        file(`script.${ext}`, PHP, type.toLowerCase()),
        file(`old.${ext}`, Buffer.from('d0cf11e0a1b11ae1', 'hex'), 'application/octet-stream'),
      ]
      const req = createMockRequest({ files })
      void service.processFiles()(req, createMockResponse(), createMockNext())
      expect(req.body.fileBuffers.map((f: any) => [f.originalname, f.mimetype])).to.deep.equal([
        [`good.${ext}`, type],
        [`locked.${ext}`, type],
      ])
      expect(req.body.rejectedFiles.map((f: any) => f.originalname)).to.deep.equal([`script.${ext}`, `old.${ext}`])
    }
  })

  it('keeps files whose bytes match their type, and files of types with no signature', () => {
    const req = run([
      file('a.png', Buffer.from('89504e470d0a1a0a0000', 'hex'), 'image/png'),
      file('a.jpg', Buffer.from('ffd8ffe000', 'hex'), 'image/jpeg'),
      file('a.gif', Buffer.from('GIF89a..'), 'image/gif'),
      file('a.webp', Buffer.from('RIFF\0\0\0\0WEBPVP8 '), 'image/webp'),
      file('a.pdf', Buffer.from('%PDF-1.7\n'), 'application/pdf'),
      file('a.docx', Buffer.from('504b030414000600', 'hex'), MIMES.docx!),
      file('a.txt', PHP, 'text/plain'),
      file('a.csv', PHP, 'application/octet-stream'),
      // browsers on Windows send CSV files as application/vnd.ms-excel
      file('b.csv', Buffer.from('email,a@b.test'), 'application/vnd.ms-excel'),
      // stored and served as text, so the sent MIME alone does not matter
      file('shell.txt', PHP, 'image/png'),
    ])
    expect(req.body.rejectedFiles).to.deep.equal([])
    expect(req.body.fileBuffers).to.have.length(10)
  })

  it('keeps a password-protected Office file and refuses an old one named as a new one', () => {
    const ole = Buffer.from('d0cf11e0a1b11ae1', 'hex')
    const req = run([
      file('locked.docx', Buffer.concat([ole, Buffer.from('EncryptedPackage', 'utf16le')]), MIMES.docx!),
      file('old.docx', Buffer.concat([ole, Buffer.from('WordDocument', 'utf16le')]), MIMES.docx!),
    ])
    expect(req.body.fileBuffers.map((f: any) => f.originalname)).to.deep.equal(['locked.docx'])
    expect(req.body.rejectedFiles.map((r: any) => r.originalname)).to.deep.equal(['old.docx'])
  })

  it('checks nothing on a route that does not ask for it', () => {
    const req = run([file('shell.png', PHP, 'image/png')], false)
    expect(req.body.rejectedFiles).to.deep.equal([])
    expect(req.body.fileBuffers).to.have.length(1)
  })

  it('rejects a script stored or named as a type it is not', () => {
    const req = run([
      file('shell.png', PHP, 'image/png'),
      file('shell.png', PHP, 'application/octet-stream'),
      file('fake.pdf', PHP, 'application/pdf'),
      file('fake.docx', PHP, MIMES.docx!),
      // a matching MIME does not excuse the extension it is stored and served as
      file('real.pdf', Buffer.from('89504e470d0a1a0a0000', 'hex'), 'image/png'),
      file('shell.png', Buffer.concat([Buffer.from('ffd8ff', 'hex'), PHP]), 'image/jpeg'),
      // the stored path, not the sent name, sets the type it is served as
      { ...file('notes.txt', PHP, 'text/plain'), filePath: 'KB/shell.png' },
      // storage reads the file name too
      { ...file('shell.png', PHP, 'application/octet-stream'), filePath: 'KB/shell.txt' },
      // a stored path with no known extension falls back to the name's type
      { ...file('shell.png', PHP, 'application/octet-stream'), filePath: 'KB/shell' },
    ])
    expect(req.body.fileBuffers).to.deep.equal([])
    expect(req.body.rejectedFiles).to.have.length(9)
    for (const r of req.body.rejectedFiles) {
      expect(r.reason).to.equal(FileRejectionReason.UNSUPPORTED_TYPE)
      expect(r.error).to.equal("This file's content doesn't match its type. Upload the original file.")
    }
  })
})
