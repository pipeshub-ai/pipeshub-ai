import { expect } from 'chai'
import sinon from 'sinon'
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command'
import { apiStoredRecords } from '../../../../src/modules/enterprise_search/utils/internal-record-fields'
import { redactSearchesFor, viewerOf, withShownProvenance } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'

/**
 * A saved search keeps the records as the person who ran it was told them. Whoever reads the history later
 * (the search can be shared) may not read the folders above a record, so a saved copy names none of them:
 * no parent id, no record group id, no source path. The record itself is kept.
 */

const HIDDEN = 'Board Restructuring'
const saved = () => ({
  _key: 'rec-1',
  recordName: 'report.docx',
  connectorId: 'app-1',
  connectorName: 'BOX',
  parentNodeId: 'folder-1',
  externalParentId: 'ext-folder-1',
  recordGroupId: 'drive-1',
  externalGroupId: 'ext-drive-1',
  rootRecordGroupId: 'drive-1',
  filePath: `/${HIDDEN}/report.docx`,
  fileRecord: { name: 'report.docx', path: `/drive/root:/${HIDDEN}`, webUrl: 'https://files.example/r' },
})
const FOLDER_WORDS = [HIDDEN, 'folder-1', 'drive-1']

describe('saved search records name no folder above a record', () => {
  for (const [label, records] of [
    ['as JSON strings in a map', new Map([['rec-1', JSON.stringify(saved())]])],
    ['as objects', { 'rec-1': saved() }],
  ] as const) {
    it(`clears the parents and source paths of records stored ${label}`, () => {
      const out = apiStoredRecords(records) as Record<string, unknown>
      const raw = out['rec-1']
      const record = (typeof raw === 'string' ? JSON.parse(raw) : raw) as Record<string, any>
      for (const word of FOLDER_WORDS) expect(JSON.stringify(record)).not.to.include(word)
      expect(record).to.include({
        parentNodeId: null, externalParentId: null, recordGroupId: null, externalGroupId: null,
        rootRecordGroupId: null, filePath: null,
      })
      expect(record.fileRecord).to.deep.equal({ name: 'report.docx', path: null, webUrl: 'https://files.example/r' })
      expect(record).to.include({ _key: 'rec-1', recordName: 'report.docx', connectorId: 'app-1', connectorName: 'BOX' })
    })
  }

  it('adds no field a record did not carry', () => {
    const out = apiStoredRecords({ 'rec-2': { _key: 'rec-2', recordName: 'a.pdf' } })
    expect(out).to.deep.equal({ 'rec-2': { _key: 'rec-2', recordName: 'a.pdf' } })
  })
})

/**
 * SharePoint's and OneDrive's web addresses and Dropbox's path links spell the folders above an item. A stored copy
 * (a saved search's records and hits, a conversation's citations) is answered with the record's own page for every
 * reader, as the query service answers a new one. Box and Drive links name only the item and stay.
 */
describe('stored copies give the record page for a source link that spells folders', () => {
  const link = (connector: string) => `https://${connector.toLowerCase()}.example/${HIDDEN}/report.docx`

  for (const connector of ['ONEDRIVE', 'SHAREPOINT ONLINE', 'DROPBOX']) {
    it(`a saved ${connector} record`, () => {
      const out = apiStoredRecords({
        'rec-1': { ...saved(), connectorName: connector, webUrl: link(connector), fileRecord: { webUrl: link(connector), path: null } },
      }) as Record<string, any>
      expect(out['rec-1']).to.include({ webUrl: '/record/rec-1', hideWeburl: true })
      expect(out['rec-1'].fileRecord.webUrl).to.equal('/record/rec-1')
      expect(JSON.stringify(out)).not.to.include(HIDDEN)
    })

    it(`a ${connector} citation of a stored conversation`, async () => {
      const rows = [{
        _id: 'a1', messageType: 'bot_response', content: 'a [1]',
        citations: [{ citationData: { _id: 'c1', content: 't', metadata: { recordId: 'rec-1', connector, webUrl: link(connector) } } }],
      }]
      const shown: any[] = await withShownProvenance({} as any, viewerOf('cccccccccccccccccccccccc', 'bbbbbbbbbbbbbbbbbbbbbbbb'), rows)
      expect(shown[0].citations[0].citationData.metadata).to.include({ webUrl: '/record/rec-1', hideWeburl: true })
      expect(JSON.stringify(shown)).not.to.include(HIDDEN)
    })
  }

  it('a Box record keeps its link', () => {
    const out = apiStoredRecords({ 'rec-1': { _key: 'rec-1', connectorName: 'BOX', webUrl: 'https://app.box.com/file/9' } }) as Record<string, any>
    expect(out['rec-1']).to.deep.equal({ _key: 'rec-1', connectorName: 'BOX', webUrl: 'https://app.box.com/file/9' })
  })

  // A write could store the knowledge base's name over a missing one, and a stored copy has no app to check it by.
  it('a copy naming the knowledge base gives the record page', async () => {
    const out = apiStoredRecords({ 'rec-1': { ...saved(), connectorName: 'KB', webUrl: link('sharepoint') } }) as Record<string, any>
    expect(out['rec-1']).to.include({ webUrl: '/record/rec-1', hideWeburl: true })
    const rows = [{
      _id: 'a1', messageType: 'bot_response', content: 'a [1]',
      citations: [{ citationData: { _id: 'c1', content: 't', metadata: { recordId: 'rec-1', connector: 'KB', webUrl: link('sharepoint') } } }],
    }]
    const shown: any[] = await withShownProvenance({} as any, viewerOf('cccccccccccccccccccccccc', 'bbbbbbbbbbbbbbbbbbbbbbbb'), rows)
    expect(shown[0].citations[0].citationData.metadata).to.include({ webUrl: '/record/rec-1', hideWeburl: true })
    expect(JSON.stringify(shown)).not.to.include(HIDDEN)
  })
})

/**
 * A saved search keeps the records as the searcher was told them, their own folder trail (`location`) among them.
 * Whoever reads the search later is given no provenance from the copy: it is worked out per reader when read.
 */
describe('saved search records carry no saver trail', () => {
  for (const [label, records] of [
    ['as JSON strings', new Map([['rec-1', JSON.stringify({ _key: 'rec-1', connectorId: 'a', connectorName: 'BOX', location: `Box / Ops Drive / ${HIDDEN}` })]])],
    ['as objects', { 'rec-1': { _key: 'rec-1', connectorId: 'a', connectorName: 'BOX', location: `Box / Ops Drive / ${HIDDEN}`, author: { name: 'x' } } }],
  ] as const) {
    it(`a stored record answers no location or other provenance (${label})`, () => {
      const out = apiStoredRecords(records) as Record<string, unknown>
      const raw = out['rec-1']
      const record = (typeof raw === 'string' ? JSON.parse(raw) : raw) as Record<string, unknown>
      expect(JSON.stringify(record)).not.to.include(HIDDEN)
      for (const key of ['location', 'author', 'lastModifiedBy', 'sourceCreatedAtTimestamp', 'sourceLastModifiedTimestamp'])
        expect(record).not.to.have.property(key)
    })
  }

  it('an unknown or new source keeps no link either', () => {
    const out = apiStoredRecords({ 'rec-1': { _key: 'rec-1', connectorName: 'SOME_NEW_SOURCE', webUrl: `https://x.example/${HIDDEN}/f` } }) as Record<string, any>
    expect(out['rec-1']).to.include({ webUrl: '/record/rec-1', hideWeburl: true })
  })
})

/** An old saved search holds its hits' source links as the query service answered them then. */
describe('a saved hit of a source whose link spells folders is read with the record page', () => {
  const VIEWER = 'cccccccccccccccccccccccc'
  const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb'
  afterEach(() => sinon.restore())

  for (const connector of ['ONEDRIVE', 'SHAREPOINT ONLINE', 'DROPBOX']) {
    it(`a ${connector} hit`, async () => {
      sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
        const asked: string[] = (this.body ? JSON.parse(this.body) : {}).recordIds ?? []
        return { statusCode: 200, data: { accessible: asked, accessibleUrls: [], unmatchedUrls: [] } } as any
      })
      const search = {
        userId: VIEWER, orgId: ORG, query: 'q', records: {},
        citationIds: [{ _id: 'h1', content: 't', metadata: { recordId: 'rec-1', connector, webUrl: `https://files.example/${HIDDEN}/report.docx` } }],
      }
      const appConfig: any = { aiBackend: 'http://localhost:8000', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' }
      const [shown]: any[] = await redactSearchesFor(appConfig, viewerOf(VIEWER, ORG, null), [search as any])
      expect(shown.citationIds[0].metadata).to.include({ webUrl: '/record/rec-1', hideWeburl: true })
      expect(JSON.stringify(shown)).not.to.include(HIDDEN)
    })
  }
})

describe('a public page citation keeps its own address', () => {
  // A repository or web page has no stored record: its recordId is its address, never a record key.
  for (const meta of [
    { connector: 'REPOSITORY', origin: 'REPOSITORY', sourceKind: 'web' },
    { connector: 'WEB', origin: 'WEB_SEARCH' },
  ]) {
    it(`a ${meta.connector} citation of a stored conversation`, async () => {
      const page = 'https://github.com/acme/tool/blob/main/README.md'
      const rows = [{
        _id: 'a1', messageType: 'bot_response', content: 'a [1]',
        citations: [{ citationData: { _id: 'c1', content: 't', metadata: { ...meta, recordId: page, webUrl: `${page}#:~:text=Install` } } }],
      }]
      const shown: any[] = await withShownProvenance({} as any, viewerOf('cccccccccccccccccccccccc', 'bbbbbbbbbbbbbbbbbbbbbbbb'), rows)
      const shownMeta = shown[0].citations[0].citationData.metadata
      expect(shownMeta.webUrl).to.equal(`${page}#:~:text=Install`)
      expect(shownMeta.hideWeburl).to.not.equal(true)
    })
  }
})

describe('a live citation gets no record page', () => {
  // A file a tool read straight from its connector names a temporary `live:` id: no record was saved, so `/record/live:...` opens nothing.
  const LIVE = 'live:onedrive:abc'

  it('a stored conversation keeps the link the query service gave it', async () => {
    const rows = [{
      _id: 'a1', messageType: 'bot_response', content: 'a [1]',
      citations: [{ citationData: { _id: 'c1', content: 't', metadata: { recordId: LIVE, connector: 'ONEDRIVE', webUrl: '', hideWeburl: true } } }],
    }]
    const shown: any[] = await withShownProvenance({} as any, viewerOf('cccccccccccccccccccccccc', 'bbbbbbbbbbbbbbbbbbbbbbbb'), rows)
    expect(shown[0].citations[0].citationData.metadata).to.include({ webUrl: '', hideWeburl: true })
  })

  it('a stored record copy is not given one', () => {
    const out = apiStoredRecords({ [LIVE]: { _key: LIVE, connectorName: 'ONEDRIVE', webUrl: '' } }) as Record<string, any>
    expect(out[LIVE].webUrl).to.equal('')
  })
})
