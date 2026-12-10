import { Schema } from 'mongoose';

const filterItemSchema = new Schema(
  {
    id: String,
    name: String,
    nodeType: String,
    connector: String,
    extension: String,
    mimeType: String,
    mentioned: Boolean,
  },
  { _id: false },
);

/**
 * The scope a user message ran with, as the chat UI restores it.
 *
 * Used as `{ type: appliedFiltersSchema, default: undefined }`: a message sent without a scope stores
 * no `appliedFilters` at all. A nested path of arrays would default to five empty lists, which reads
 * back as "every source switched off" and turns an agent chat's later turns into searches of nothing.
 */
export const appliedFiltersSchema = new Schema(
  {
    apps: [filterItemSchema],
    kb: [filterItemSchema],
    recordGroups: [filterItemSchema],
    records: [filterItemSchema],
    recordsExact: [filterItemSchema],
    // No default: a turn that picked no people keeps the stored shape it always had.
    people: {
      type: [
        {
          roles: [String],
          ids: [String],
          labels: [String],
          _id: false,
        },
      ],
      default: undefined,
    },
  },
  { _id: false },
);
