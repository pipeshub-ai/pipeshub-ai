/**
 * Uploads by a connected app (personal access token or OAuth app) whose limit
 * names a folder but not the whole collection. The connector service decides;
 * these pin which of its answers the gateway acts on. The real decision is
 * covered by integration-tests/security/test_connection_limit_uploads.py.
 */
import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { ConnectorServiceCommand } from '../../../../src/libs/commands/connector_service/connector.service.command'
import * as kbUtils from '../../../../src/modules/knowledge_base/utils/utils'
import {
  updateRecord,
  uploadRecords,
} from '../../../../src/modules/knowledge_base/controllers/kb_controllers'
import { CONNECTION_OUTSIDE_MESSAGE } from '../../../../src/libs/utils/connection-limit'

const NO_UPLOAD = 'You do not have permission to upload to this knowledge base'
const OUTSIDE = { statusCode: 403, data: { detail: CONNECTION_OUTSIDE_MESSAGE } }
const NO_ROLE = { statusCode: 403, data: { detail: 'Insufficient permissions on knowledge base.' } }
const OK = { statusCode: 200, data: {} }
const LIMIT = { apps: [], recordGroups: [], records: ['folder-1'] }

/** The two ways a limit rides on the request user. */
const TOKENS = {
  'personal access token': { knowledgeLimit: LIMIT },
  'OAuth app': { oauthAppKnowledgeLimit: LIMIT },
}

type Answer = { statusCode: number; data?: unknown }

/** A connector service that answers by route; every call is recorded as "METHOD path". */
function connector(answers: Record<string, Answer>) {
  const calls: string[] = []
  sinon.stub(ConnectorServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    const call = `${this.method} ${String(this.uri).replace('http://connector/api/v1/', '')}`
    calls.push(call === 'PUT kb/record/rec-1' && String(this.body).includes('checkOnly') ? `${call} checkOnly` : call)
    const answer = answers[calls[calls.length - 1] as string]
    if (!answer) throw new Error(`unexpected connector call: ${calls[calls.length - 1]}`)
    return answer as any
  })
  return calls
}

const appConfig: any = {
  connectorBackend: 'http://connector',
  storage: { endpoint: 'http://storage' },
  scopedJwtSecret: 'test-scoped-secret',
}
const keyValueStore: any = { get: sinon.stub().resolves(null), set: sinon.stub().resolves() }

const request = (user: object, overrides: object): any => ({
  headers: { authorization: 'Bearer t' },
  params: {},
  query: {},
  body: {},
  user: { userId: 'user-1', orgId: 'org-1', ...user },
  context: { requestId: 'req-1' },
  socket: { setTimeout: sinon.stub() },
  on: sinon.stub(),
  ...overrides,
})

const response = (): any => {
  const res: any = { headersSent: false }
  for (const name of ['status', 'json', 'end', 'write', 'writeHead', 'flush', 'setHeader']) {
    res[name] = sinon.stub().returns(res)
  }
  return res
}

const file = () => ({
  originalname: 'a.md',
  mimetype: 'text/markdown',
  size: 3,
  filePath: 'a.md',
  lastModified: 1,
  buffer: Buffer.from('new'),
})

for (const [token, user] of Object.entries(TOKENS)) {
  describe(`a ${token} limited to a folder: upload`, () => {
    let stored: sinon.SinonStub
    let processed: sinon.SinonStub
    beforeEach(() => {
      stored = sinon.stub(kbUtils, 'createPlaceholderDocument').resolves({ documentId: 'd', documentName: 'a' })
      processed = sinon.stub(kbUtils, 'processUploadsInBackground').resolves({ succeeded: 1, failed: 0 })
    })
    afterEach(() => sinon.restore())

    const upload = async (answers: Record<string, Answer>, folderId?: string) => {
      const calls = connector(answers)
      const next = sinon.stub()
      await uploadRecords(keyValueStore, appConfig)(
        request(user, { params: { kbId: 'kb-1' }, query: folderId ? { folderId } : {}, body: { fileBuffers: [file()] } }),
        response(),
        next,
      )
      return { calls, error: next.firstCall?.args[0] }
    }
    const KB = 'GET kb/kb-1'
    const FOLDER = 'GET kb/kb-1/folder/folder-1/validate'
    const refused = async (answers: Record<string, Answer>, status: number, message?: string, folderId?: string) => {
      const { error } = await upload(answers, folderId)
      expect(error?.statusCode).to.equal(status)
      if (message) expect(error.message).to.equal(message)
      expect(stored.called, 'nothing may be stored').to.equal(false)
    }

    it('uploads into the folder when the folder check allows it', async () => {
      const { error } = await upload({ [KB]: OUTSIDE, [FOLDER]: OK }, 'folder-1')
      expect(error).to.equal(undefined)
      expect(stored.calledOnce).to.equal(true)
      expect(processed.firstCall.args[4]).to.equal('http://connector/api/v1/kb/kb-1/folder/folder-1/upload')
    })

    it('does not upload to the collection root, and says the limit is why', async () => {
      await refused({ [KB]: OUTSIDE }, 403, CONNECTION_OUTSIDE_MESSAGE)
    })

    it('does not upload into a folder outside the limit', async () => {
      await refused({ [KB]: OUTSIDE, [FOLDER]: OUTSIDE }, 403, CONNECTION_OUTSIDE_MESSAGE, 'folder-1')
    })

    it('keeps the permission message when the person may not write', async () => {
      await refused({ [KB]: OUTSIDE, [FOLDER]: NO_ROLE }, 403, NO_UPLOAD, 'folder-1')
    })

    it('does not name the collection when the folder is not found, as for a file id sent as the folder', async () => {
      const notFound = { statusCode: 404, data: { detail: "The folder was not found in knowledge base 'Secret'" } }
      await refused({ [KB]: OUTSIDE, [FOLDER]: notFound }, 403, CONNECTION_OUTSIDE_MESSAGE, 'folder-1')
    })

    for (const [why, status] of [['in the trash', 409], ['unreadable', 503]] as const) {
      it(`does not upload when the folder is ${why}`, async () => {
        await refused({ [KB]: OUTSIDE, [FOLDER]: { statusCode: status } }, status, undefined, 'folder-1')
      })
    }

    it('asks the folder once, so a folder deleted meanwhile cannot name the collection', async () => {
      const { calls } = await upload({ [KB]: OUTSIDE, [FOLDER]: OK }, 'folder-1')
      expect(calls.filter((call) => call === FOLDER)).to.have.length(1)
    })

    it('takes no other 403 of the collection check for the limit', async () => {
      await refused({ [KB]: NO_ROLE }, 403, NO_UPLOAD, 'folder-1')
    })
  })

  describe(`a ${token} limited to a folder: new version of a file`, () => {
    let stored: sinon.SinonStub
    beforeEach(() => {
      stored = sinon.stub(kbUtils, 'uploadNextVersionToStorage').resolves({ restorePrevious: async () => {} } as any)
    })
    afterEach(() => sinon.restore())

    const CHECK = 'PUT kb/record/rec-1 checkOnly'
    const SAVE = 'PUT kb/record/rec-1'
    const replace = async (answers: Record<string, Answer>, record: object, who: object = user) => {
      const calls = connector({
        'GET records/rec-1': {
          statusCode: 200,
          data: {
            knowledgeBase: null,
            record: { externalRecordId: 'd', mimeType: 'text/markdown', recordName: 'a', ...record },
          },
        },
        ...answers,
      })
      const next = sinon.stub()
      await updateRecord(keyValueStore, appConfig)(
        request(who, { params: { recordId: 'rec-1' }, body: { fileBuffer: file() } }),
        response(),
        next,
      )
      return { calls, error: next.firstCall?.args[0] }
    }
    const refused = async (answers: Record<string, Answer>, record: object, message: string, who: object = user) => {
      const { calls, error } = await replace(answers, record, who)
      expect(error?.statusCode).to.equal(403)
      expect(error.message).to.equal(message)
      expect(stored.called, 'nothing may be stored').to.equal(false)
      expect(calls).to.not.include(SAVE)
    }
    const inFolder = { parentNodeId: 'folder-1' }

    it('replaces a file whose folder is inside the limit', async () => {
      const { calls, error } = await replace(
        { [CHECK]: OK, [SAVE]: { statusCode: 200, data: { updatedRecord: {} } } },
        inFolder,
      )
      expect(error).to.equal(undefined)
      expect(stored.calledOnce).to.equal(true)
      expect(calls.indexOf(CHECK)).to.equal(1)
    })

    it('asks the connector about the folder when the record answer hides it', async () => {
      await refused({ [CHECK]: OUTSIDE }, { parentNodeId: null }, CONNECTION_OUTSIDE_MESSAGE)
    })

    it('keeps the permission message when the person may not write', async () => {
      await refused({ [CHECK]: NO_ROLE }, inFolder, NO_UPLOAD)
    })

    it('does not replace when the check says the file is outside the limit', async () => {
      await refused({ [CHECK]: OUTSIDE }, inFolder, CONNECTION_OUTSIDE_MESSAGE)
    })

    it('gives no new way in to a caller without a limit', async () => {
      await refused({}, inFolder, 'You do not have permission to edit this record', {})
    })
  })
}
