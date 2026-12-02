import mongoose, { Document, Schema, Model } from 'mongoose';

interface IBoundingBox {
  x: number;
  y: number;
}

export interface ICitationMetadata {
  blockNum?: number[];
  pageNum?: number[];
  sheetNum?: number;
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
  /** A page from a site the organization marked approved. */
  approvedSource?: boolean;
  /** ISO time the cited record was last updated at its source. */
  updatedAt?: string;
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

const boundingBoxSchema = new Schema<IBoundingBox>({
  x: { type: Number, required: true },
  y: { type: Number, required: true },
});

const citationMetadataSchema = new Schema<ICitationMetadata>({
  blockNum: [{ type: Number }],
  pageNum: [{ type: Number }],
  sheetNum: { type: Number },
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
  recordName: { type: String, required: true },
  origin: { type: String, required: true },
  extension: { type: String },
  _id: { type: String },
  score: { type: Number },
  _collection_name: { type: String },
  webUrl: { type: String },
  previewRenderable: { type: Boolean, default: true },
  hideWeburl: { type: Boolean },
  approvedSource: { type: Boolean },
  updatedAt: { type: String },
});

const citationSchema = new Schema<ICitation, ICitationModel>(
  {
    content: { type: String, required: true },
    chunkIndex: { type: Number, required: true },
    metadata: { type: citationMetadataSchema, required: true },
    citationType: { type: String, required: true },
  },
  {
    timestamps: true,
  },
);

// Create text index on citation content
citationSchema.index({ content: 'text' });

// Create index on common metadata fields for efficient querying
citationSchema.index({ 'metadata.recordId': 1 });
citationSchema.index({ 'metadata.recordName': 1 });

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
