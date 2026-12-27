import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { CHAT_TEXT } from '../../../../src/libs/repositories/conversation/citation-fields'

describe('enterprise_search/schema/citation.schema', () => {
  afterEach(() => {
    sinon.restore()
  })

  let Citation: mongoose.Model<any>

  before(() => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    const mod = require('../../../../src/modules/enterprise_search/schema/citation.schema')
    Citation = mod.default
  })

  it('should export the Citation model as default', () => {
    expect(Citation).to.exist
    expect(Citation.modelName).to.equal('citation')
  })

  describe('schema paths', () => {
    it('should have content as required string', () => {
      const path = Citation.schema.path('content')
      expect(path).to.exist
      expect(path).to.have.property('isRequired', true)
      expect(path.instance).to.equal('String')
    })

    it('should have chunkIndex as required number', () => {
      const path = Citation.schema.path('chunkIndex')
      expect(path).to.exist
      expect(path).to.have.property('isRequired', true)
      expect(path.instance).to.equal('Number')
    })

    it('should have metadata as required', () => {
      const path = Citation.schema.path('metadata')
      expect(path).to.exist
    })

    it('should have citationType as required string', () => {
      const path = Citation.schema.path('citationType')
      expect(path).to.exist
      expect(path).to.have.property('isRequired', true)
    })
  })

  describe('metadata sub-schema', () => {
    it('keeps the slide a presentation is cited by', () => {
      const cited = new Citation({ metadata: { slideNumber: 5, pageNum: [5] } })
      expect(cited.metadata.slideNumber).to.equal(5)
    })

    it('should have orgId as required', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('orgId')).to.exist
    })

    it('should have mimeType as required', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('mimeType')).to.exist
    })

    it('should have recordId as required', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('recordId')).to.exist
    })

    it('should have recordName as required', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('recordName')).to.exist
    })

    it('should have origin as required', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('origin')).to.exist
    })

    it('should have optional array fields', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('blockNum')).to.exist
      expect(metadataSchema!.path('pageNum')).to.exist
      expect(metadataSchema!.path('departments')).to.exist
      expect(metadataSchema!.path('topics')).to.exist
      expect(metadataSchema!.path('languages')).to.exist
      expect(metadataSchema!.path('bounding_box')).to.exist
    })

    it('should have optional string fields', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('sheetName')).to.exist
      expect(metadataSchema!.path('connector')).to.exist
      expect(metadataSchema!.path('recordType')).to.exist
      expect(metadataSchema!.path('blockType')).to.exist
      expect(metadataSchema!.path('blockText')).to.exist
    })

    it('keeps the connector instance id, not only the kind of source', () => {
      // `connector` is e.g. SLACK, shared by every Slack instance; the UI needs
      // the instance to tell a demo connector's records from real ones.
      const metadataSchema = Citation.schema.path('metadata').schema
      expect(metadataSchema!.path('connectorId')).to.exist
      expect(metadataSchema!.path('connectorId').instance).to.equal('String')

      const citation = new Citation({
        content: 'c',
        chunkIndex: 1,
        citationType: 'vectordb|document',
        metadata: {
          orgId: 'o1',
          mimeType: 'text/markdown',
          recordId: 'r1',
          recordName: 'INC-2031',
          origin: 'CONNECTOR',
          connector: 'JIRA',
          connectorId: 'demo-connector-1',
        },
      })
      expect(citation.metadata.connectorId).to.equal('demo-connector-1')
    })

    it('keeps the connector instance name and the record sync time on save', () => {
      // Fields missing from the sub-schema are silently dropped by Mongoose,
      // so a reloaded answer would lose them while a streaming one shows them.
      const citation = new Citation({
        content: 'c',
        chunkIndex: 1,
        citationType: 'vectordb|document',
        metadata: {
          orgId: 'o1',
          mimeType: 'application/pdf',
          recordId: 'r1',
          recordName: 'Q3 plan.pdf',
          origin: 'CONNECTOR',
          connector: 'SHAREPOINT ONLINE',
          connectorId: 'c-1',
          connectorInstanceName: 'Marketing SharePoint',
          updatedAt: '2026-10-01T08:00:00+00:00',
        },
      })
      const saved = citation.toObject().metadata
      expect(saved.connectorInstanceName).to.equal('Marketing SharePoint')
      expect(saved.updatedAt).to.equal('2026-10-01T08:00:00+00:00')
    })

    it('publishes connectorId in the citation metadata the API returns', () => {
      // eslint-disable-next-line @typescript-eslint/no-require-imports
      const yaml = require('js-yaml')
      // eslint-disable-next-line @typescript-eslint/no-require-imports
      const { readFileSync } = require('fs')
      // eslint-disable-next-line @typescript-eslint/no-require-imports
      const { join } = require('path')
      const spec = yaml.load(
        readFileSync(
          join(__dirname, '..', '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'),
          'utf8',
        ),
      ) as { components: { schemas: Record<string, { properties: Record<string, unknown> }> } }
      const published = spec.components.schemas.PersistedSemanticSearchCitationMetadata
      expect(published!.properties).to.have.property('connectorId')
      // Search hits carry the instance name too; both schemas forbid unlisted fields.
      expect(spec.components.schemas.SemanticSearchHitMetadata!.properties).to.have.property('connectorInstanceName')
      expect(published!.properties).to.include.keys('connectorInstanceName', 'updatedAt')
    })

    describe('the verification fields (MEM-V2-CIT-1a, CIT-01)', () => {
      const fields = {
        sourceKind: 'indexed',
        externalRevisionId: 'etag-7',
        blockId: 'blk-1',
        span: { start: 4, end: 19 },
        quote: { exact: 'ships in May', prefix: 'The plan ', suffix: '.' },
        blockHash: 'sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=',
        quoteHash: 'sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=',
        recordHash: 'md5-1B2M2Y8AsgTpgAmY7PhCfg==',
        fetchedAt: '2026-12-15T10:00:00.000Z',
        indexedAt: '2026-12-14T09:30:00.000Z',
      }
      const base = { orgId: 'o1', mimeType: 'text/plain', recordId: 'r1', recordName: 'n', origin: 'chat' }
      const doc = (metadata: object) => ({ content: 'c', chunkIndex: 0, citationType: 't', metadata })

      it('the document schema keeps each of them as written', () => {
        const saved = new Citation(doc({ ...base, ...fields }))
        expect(saved.validateSync()).to.equal(undefined)
        expect(saved.toObject().metadata).to.deep.include(fields)
      })

      it('a chat citation saved as a document keeps none of its text, its text-fragment link included', async () => {
        const saved = new Citation(doc({ ...base, ...fields, sourceKind: 'chat', webUrl: '/chat/c1#:~:text=the%20words' }))
        await saved.validate()
        const kept = saved.toObject().metadata
        for (const k of ['quote', 'blockText', 'recordName', 'webUrl']) expect(kept, k).to.not.have.property(k)
      })

      it('the document schema, the PostgreSQL shape and the published schema list the same metadata fields', () => {
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        const { shapeCitationMetadata } = require('../../../../src/libs/repositories/conversation/stored-shapes')
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        const yaml = require('js-yaml')
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        const { readFileSync } = require('fs')
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        const { join } = require('path')
        const mongoPaths = Object.keys(Citation.schema.path('metadata').schema!.paths)
          .map((p) => p.split('.')[0]!)
          .filter((p) => p !== '__v')
        // Every field set, the verification fields well-formed (a malformed one is dropped by design).
        const everyField = { ...Object.fromEntries(mongoPaths.map((p) => [p, 1])), ...fields }
        const pgKeys = Object.keys(shapeCitationMetadata(everyField))
        expect([...new Set(pgKeys)].sort()).to.deep.equal([...new Set(mongoPaths)].sort())
        const spec = yaml.load(
          readFileSync(join(__dirname, '..', '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml'), 'utf8'),
        ) as { components: { schemas: Record<string, { properties: Record<string, unknown> }> } }
        const published = Object.keys(spec.components.schemas.PersistedSemanticSearchCitationMetadata!.properties)
        // Added when a conversation is read, for its viewer; never stored.
        const readTime = ['sourceCreatedAtTimestamp', 'sourceLastModifiedTimestamp', 'location', 'author', 'lastModifiedBy']
        // An internal field of the search pipeline the API never returns.
        const stored = [...new Set(mongoPaths)].filter((p) => p !== '_collection_name')
        expect([...published].sort()).to.deep.equal([...stored, ...readTime].sort())
      })

      it('the published schema admits every citation the stores keep, and still requires a record citation\'s name', async () => {
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        const Ajv = require('ajv')
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        const { spec } = require('../../ai_mode/support/spec-schemas')
        // `nullable` as OpenAPI 3.0 means it; formats are not what this checks (the spec names a custom `objectId`).
        const ajv = new Ajv({ nullable: true, allErrors: true, unknownFormats: 'ignore', logger: false })
        ajv.addSchema({ components: { schemas: spec.components.schemas } }, 'spec')
        const schemaErrors = (pointer: string, value: unknown): string | null => {
          const validate = ajv.getSchema(`spec#/components/schemas/${pointer}`)
          return validate(value) ? null : JSON.stringify(validate.errors)
        }
        // eslint-disable-next-line @typescript-eslint/no-require-imports
        const { cleanCitation } = require('../../../../src/libs/repositories/conversation/citation-fields')
        const SCHEMA = 'PersistedSemanticSearchCitationMetadata'
        const asServed = (m: unknown) => JSON.parse(JSON.stringify(m))
        for (const sourceKind of ['chat', ' Chat ']) {
          const kept = cleanCitation('c', { ...base, ...fields, sourceKind }).metadata
          expect(kept).to.not.have.property('recordName')
          expect(schemaErrors(SCHEMA, asServed(kept)), 'a chat citation as the repositories keep it').to.equal(null)
          const saved = new Citation(doc({ ...base, ...fields, sourceKind }))
          // What save() and insertMany() run before writing: it removes the text.
          await saved.validate()
          expect(schemaErrors(SCHEMA, asServed(saved.toObject().metadata)), 'a chat citation as Mongo keeps it').to.equal(null)
        }
        expect(schemaErrors(SCHEMA, asServed(cleanCitation('c', { ...base, ...fields }).metadata))).to.equal(null)
        const nameless: Partial<typeof base> = { ...base }
        delete nameless.recordName
        expect(schemaErrors(SCHEMA, { ...nameless, sourceKind: 'indexed' })).to.not.equal(null)
        expect(schemaErrors(SCHEMA, nameless)).to.not.equal(null)

        // What the stores never keep, the published schema refuses too: text on a chat citation, a partial span or quote.
        const chat = asServed(cleanCitation('c', { ...base, ...fields, sourceKind: 'chat' }).metadata)
        for (const text of [{ quote: fields.quote }, { blockText: 'x' }, { recordName: 'n' }])
          expect(schemaErrors(SCHEMA, { ...chat, ...text }), `a chat citation with ${Object.keys(text)[0]}`).to.not.equal(null)
        const record = { ...base, ...fields }
        expect(schemaErrors(SCHEMA, record)).to.equal(null)
        for (const partial of [{ span: { start: 1 } }, { quote: { prefix: 'a' } }, { quote: { exact: '' } }, { quote: { exact: 'x'.repeat(8193) } }])
          expect(schemaErrors(SCHEMA, { ...record, ...partial }), JSON.stringify(partial).slice(0, 40)).to.not.equal(null)
      })

      it('an older reader (a schema without them) loads a newer citation without error and reads its old fields the same', () => {
        const oldMeta = Citation.schema.path('metadata').schema!.clone()
        for (const k of Object.keys(fields)) if (k !== 'sourceKind') oldMeta.remove(k)
        const OldCitation = mongoose.model(
          'citation_cit1a_old_reader',
          new mongoose.Schema({
            content: String, chunkIndex: Number, citationType: String, metadata: { type: oldMeta, required: true },
          }),
        )
        const stored = { _id: new mongoose.Types.ObjectId(), ...doc({ ...base, ...fields }) }
        const read = OldCitation.hydrate(stored)
        expect(read.validateSync()).to.equal(undefined)
        const plain = read.toObject() as { metadata: Record<string, unknown> }
        expect(plain.metadata).to.include(base)
        expect(plain.metadata.sourceKind).to.equal(fields.sourceKind)
      })

      it('a chat citation keeps its references and hashes and no text: no quote, block text, content, name or link (R4-1)', async () => {
        const saved = new Citation({
          ...doc({ ...base, ...fields, sourceKind: 'chat', recordName: '', blockText: 'SECRET', webUrl: 'https://x/#:~:text=SECRET' }),
          content: 'SECRET',
        })
        // validate() is what save() and insertMany() run before writing.
        await saved.validate()
        expect(saved.content).to.equal('')
        const meta = saved.toObject().metadata as Record<string, unknown>
        expect(meta).to.not.have.any.keys(...CHAT_TEXT)
        expect(meta).to.include({ sourceKind: 'chat', blockId: fields.blockId, quoteHash: fields.quoteHash })
        expect(meta.span).to.deep.equal(fields.span)
      })

      it('a malformed field is dropped and the citation still validates (no cast error fails the write)', async () => {
        const saved = new Citation(doc({ ...base, span: 'x', quote: 'q', blockHash: {}, blockId: 'blk-1' }))
        await saved.validate()
        const meta = saved.toObject().metadata as Record<string, unknown>
        expect(meta).to.not.have.any.keys('span', 'quote', 'blockHash')
        expect(meta.blockId).to.equal('blk-1')
      })

      it('a citation without them stores no trace of them', () => {
        const meta = new Citation(doc(base)).toObject().metadata as Record<string, unknown>
        expect(meta).to.not.have.any.keys(...Object.keys(fields))
      })
    })

    it('should have recordVersion with default 0', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      const rvPath = metadataSchema!.path('recordVersion')
      expect(rvPath).to.exist
      expect((rvPath as unknown as { defaultValue: unknown }).defaultValue).to.equal(0)
    })

    it('should have previewRenderable with default true', () => {
      const metadataSchema = Citation.schema.path('metadata').schema
      const prPath = metadataSchema!.path('previewRenderable')
      expect(prPath).to.exist
      expect((prPath as unknown as { defaultValue: unknown }).defaultValue).to.equal(true)
    })
  })

  describe('static method', () => {
    it('should have createFromAIResponse static method', () => {
      expect(Citation.schema.statics.createFromAIResponse).to.be.a('function')
    })
  })

  describe('timestamps', () => {
    it('should have timestamps enabled', () => {
      expect(Citation.schema.options.timestamps).to.equal(true)
    })
  })

  describe('indexes', () => {
    it('should have indexes defined', () => {
      const indexes = Citation.schema.indexes()
      expect(indexes.length).to.be.greaterThan(0)
    })
  })
})
