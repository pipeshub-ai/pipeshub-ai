import mongoose, { Document, Schema, Model } from 'mongoose';
import {
  assertNotCitationUpsert,
  CHAT_CITATION_TEXT_FIELDS,
  CITATION_VERIFICATION_FIELDS,
  cleanCitation,
  cleanCitationUpdate,
  isChatCitation,
  logDroppedCitationFields,
} from '../../../libs/repositories/conversation/citation-fields';

interface IBoundingBox {
  x: number;
  y: number;
}

/** Offsets in the cited block's normalised text, end excluded. */
export interface ICitationSpan {
  start: number;
  end: number;
}

/** The verbatim text a citation rests on, with context to re-locate it (W3C TextQuoteSelector). */
export interface ICitationQuote {
  exact: string;
  prefix?: string;
  suffix?: string;
}

export interface ICitationMetadata {
  blockNum?: number[];
  pageNum?: number[];
  sheetNum?: number;
  slideNumber?: number;
  sheetName?: string;
  subcategoryLevel1?: string;
  subcategoryLevel2?: string;
  subcategoryLevel3?: string;
  categories?: string;
  departments?: string[];
  connector?: string;
  /** Connector instance the record came from; `connector` is only its kind. */
  connectorId?: string;
  /**
   * Set to `live` (P1b C-18) for a file a tool read straight from a connector:
   * `recordId` is then a temporary id, never a record, and the item is
   * `externalRecordId` in the `connector` kind's source system.
   */
  sourceKind?: string;
  externalRecordId?: string;
  /** Name the connector instance had when the answer was written. */
  connectorInstanceName?: string;
  recordType?: string;
  orgId: string;
  blockType?: string;
  blockText?: string;
  mimeType: string;
  recordId: string;
  chunkIndex: number;
  recordVersion: number;
  topics?: string[];
  languages?: string[];
  bounding_box?: IBoundingBox[];
  recordName: string;
  origin: string;
  extension: string;
  _id?: string;
  _collection_name?: string;
  score?: number;
  webUrl: string;
  previewRenderable: boolean;
  hideWeburl?: boolean;
  /** ISO time the cited record was last updated at its source. */
  updatedAt?: string;
  /** The record was deleted: the citation keeps its id and place, and no text of it. */
  recordDeleted?: boolean;
  /*
   * The verification fields (design memory-v2 3.12). Read and kept since CIT-1a; no writer sets them before CIT-1b,
   * so every reader accepts them first. An unknown value is absent, never a stand-in.
   */
  /** The source's own revision token (ETag, rev, change key). */
  externalRevisionId?: string;
  /** Stable block identity; for a chat citation, the part version. */
  blockId?: string;
  span?: ICitationSpan;
  quote?: ICitationQuote;
  /** Hashes as `<alg>-<digest>` (`sha256-…`), never a bare digest. */
  blockHash?: string;
  quoteHash?: string;
  recordHash?: string;
  /** ISO times: when the quoted content was read, and when it was last synced from its source. */
  fetchedAt?: string;
  indexedAt?: string;
}

export interface ICitation extends Document {
  content: string;
  chunkIndex: number;
  metadata: ICitationMetadata;
  citationType: string;
  createdAt: Date;
  updatedAt: Date;
}

export interface AiSearchResponse {
  searchResults: ICitation[];
  records: Record<string, any>;
}

interface ICitationModel extends Model<ICitation> {
  createFromAIResponse(aiCitation: any, orgId: string): Promise<ICitation>;
}

/**
 * The metadata a `required` check reads: the document's (`self` when the check runs on the metadata itself), or, for
 * an update run with validators, the metadata the update writes.
 */
function metadataOf(
  ctx: unknown,
  self: boolean,
): ICitationMetadata | undefined {
  if (ctx instanceof mongoose.Query) {
    const u = ctx.getUpdate() as Record<string, Record<string, unknown>> | null;
    const whole = u?.$set?.metadata ?? u?.$setOnInsert?.metadata ?? u?.metadata;
    if (whole !== undefined) return whole as ICitationMetadata;
    // A dotted write names the kind and the deletion mark on their own paths.
    const dotted = (k: string): unknown =>
      u?.$set?.[`metadata.${k}`] ?? u?.$setOnInsert?.[`metadata.${k}`];
    const fromPaths: Partial<ICitationMetadata> = {
      sourceKind: dotted('sourceKind') as string | undefined,
      recordDeleted: dotted('recordDeleted') as boolean | undefined,
    };
    return fromPaths as ICitationMetadata;
  }
  if (self) return ctx as ICitationMetadata;
  return (ctx as ICitation | undefined)?.metadata;
}

const boundingBoxSchema = new Schema<IBoundingBox>({
  x: { type: Number, required: true },
  y: { type: Number, required: true },
});

const citationMetadataSchema = new Schema<ICitationMetadata>({
  blockNum: [{ type: Number }],
  pageNum: [{ type: Number }],
  sheetNum: { type: Number },
  slideNumber: { type: Number },
  sheetName: { type: String },
  subcategoryLevel1: { type: String },
  subcategoryLevel2: { type: String },
  subcategoryLevel3: { type: String },
  categories: { type: String },
  departments: [{ type: String }],
  connector: { type: String },
  connectorId: { type: String },
  sourceKind: { type: String },
  externalRecordId: { type: String },
  connectorInstanceName: { type: String },
  recordType: { type: String },
  orgId: { type: String, required: true },
  blockType: { type: String },
  blockText: { type: String },
  mimeType: { type: String, required: true },
  recordId: { type: String, required: true },
  recordVersion: { type: Number, default: 0 },
  topics: [{ type: String }],
  languages: [{ type: String }],
  bounding_box: [boundingBoxSchema],
  // A redacted citation's name is empty; a fork copies it as it is.
  recordName: {
    type: String,
    // A chat citation names no record of the graph and holds no text (R4-1).
    required: function (
      this: ICitationMetadata | mongoose.Query<unknown, unknown>,
    ) {
      const m = metadataOf(this, true);
      return m?.recordDeleted !== true && !isChatCitation(m);
    },
  },
  origin: { type: String, required: true },
  extension: { type: String },
  _id: { type: String },
  score: { type: Number },
  _collection_name: { type: String },
  webUrl: { type: String },
  previewRenderable: { type: Boolean, default: true },
  hideWeburl: { type: Boolean },
  updatedAt: { type: String },
  recordDeleted: { type: Boolean },
  // Untyped, so a malformed value is never a cast error that fails the whole write: `cleanCitation` checks each one
  // and drops it (citation-fields.ts), the same way on both stores.
  ...Object.fromEntries(
    CITATION_VERIFICATION_FIELDS.map((k) => [k, { type: Schema.Types.Mixed }]),
  ),
});

const citationSchema = new Schema<ICitation, ICitationModel>(
  {
    content: {
      type: String,
      required: function (this: ICitation | mongoose.Query<unknown, unknown>) {
        // Validation runs before `metadata` is known to be set.
        const metadata = metadataOf(this, false);
        return metadata?.recordDeleted !== true && !isChatCitation(metadata);
      },
    },
    chunkIndex: { type: Number, required: true },
    metadata: { type: citationMetadataSchema, required: true },
    citationType: { type: String, required: true },
  },
  {
    timestamps: true,
  },
);

/*
 * Every Mongoose write form keeps the rules of `citation-fields.ts`: documents (save, create, insertMany), lean inserts,
 * bulkWrite and every update or replacement. A raw driver call bypasses them; the repositories make none for citation
 * metadata except the record redaction, which writes a whitelist (record-redaction.ts).
 */
// Built from the rule lists, not restated: a field added to the chat text list is cleared from documents too.
const GUARDED = [
  ...new Set([
    ...CITATION_VERIFICATION_FIELDS,
    ...CHAT_CITATION_TEXT_FIELDS,
    'sourceKind',
  ]),
];

/** A citation document, cleaned in place. */
function cleanDocument(doc: mongoose.Document & ICitation): void {
  const raw = doc.metadata as unknown as
    { toObject?: () => unknown } | undefined;
  const plain = typeof raw?.toObject === 'function' ? raw.toObject() : raw;
  const r = cleanCitation(doc.content, plain);
  for (const k of GUARDED) {
    if (r.metadata[k] !== undefined) doc.set(`metadata.${k}`, r.metadata[k]);
    else if (doc.get(`metadata.${k}`) !== undefined)
      doc.set(`metadata.${k}`, undefined);
  }
  doc.content = r.content as string;
  logDroppedCitationFields(r.dropped, 'mongo');
}

citationSchema.pre('validate', function () {
  cleanDocument(this);
});

/**
 * A citation passed to insertMany or bulkWrite, cleaned in place: a raw object, or a document (a lean insert or
 * `skipValidation` never runs its validate hook).
 */
function cleanRaw(doc: unknown): void {
  if (doc instanceof mongoose.Document) {
    cleanDocument(doc as mongoose.Document & ICitation);
    return;
  }
  if (!doc || typeof doc !== 'object') return;
  const d = doc as Record<string, unknown>;
  const r = cleanCitation(d.content, d.metadata);
  if (d.metadata !== undefined) d.metadata = r.metadata;
  if (d.content !== undefined || isChatCitation(r.metadata))
    d.content = r.content;
  logDroppedCitationFields(r.dropped, 'mongo');
}

function cleanedUpdate(update: unknown, replacement = false): unknown {
  const r = cleanCitationUpdate(update, replacement);
  logDroppedCitationFields(r.dropped, 'mongo');
  return r.update;
}

citationSchema.pre('insertMany', function (docs: unknown) {
  for (const doc of Array.isArray(docs) ? docs : [docs]) cleanRaw(doc);
});

citationSchema.pre('bulkWrite', function (ops: unknown) {
  for (const op of Array.isArray(ops)
    ? (ops as Record<string, Record<string, unknown>>[])
    : []) {
    if (op.insertOne) cleanRaw(op.insertOne.document);
    for (const write of [op.updateOne, op.updateMany]) {
      if (!write) continue;
      assertNotCitationUpsert(write.upsert);
      write.update = cleanedUpdate(write.update);
    }
    if (op.replaceOne) cleanRaw(op.replaceOne.replacement);
  }
});

for (const [ops, replacement] of [
  [['updateOne', 'updateMany', 'findOneAndUpdate'], false],
  [['replaceOne', 'findOneAndReplace'], true],
] as const)
  citationSchema.pre([...ops], { document: false, query: true }, function () {
    assertNotCitationUpsert(this.getOptions().upsert);
    this.setUpdate(
      cleanedUpdate(
        this.getUpdate(),
        replacement,
      ) as mongoose.UpdateQuery<ICitation>,
    );
  });

// Create text index on citation content
citationSchema.index({ content: 'text' });

// Create index on common metadata fields for efficient querying
citationSchema.index({ 'metadata.recordId': 1 });
citationSchema.index({ 'metadata.recordName': 1 });
// The org erase removes an organisation's citations by it.
citationSchema.index({ 'metadata.orgId': 1 });
// The deleted-record sweep walks an organisation's cited records in order.
citationSchema.index({ 'metadata.orgId': 1, 'metadata.recordId': 1 });

citationSchema.statics.createFromAIResponse = async function (
  aiCitation,
  orgId,
) {
  return new this({
    orgId,
    content: aiCitation.content,
    chunkIndex: aiCitation.metadata.chunkIndex,
    citationType: aiCitation.citationType,
    metadata: aiCitation.metadata,
  });
};
const Citation = mongoose.model<ICitation>('citation', citationSchema);

export default Citation;
