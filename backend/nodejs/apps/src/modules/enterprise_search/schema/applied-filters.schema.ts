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
    picked: Boolean,
    // In a copy of another person's question: a source its copier could not open, kept without its name and id.
    redacted: Boolean,
  },
  { _id: false },
);

/** A list the message did not carry stays absent: Mongoose would store a missing array as `[]`. */
const bucket = { type: [filterItemSchema], default: undefined };

/**
 * The scope a user message ran with, as the chat UI restores it.
 *
 * Used as `{ type: appliedFiltersSchema, default: undefined }`: a message sent without a scope stores
 * no `appliedFilters` at all, and a list it left out stays absent. An empty list means "none of that
 * kind"; an absent one means "not narrowed" (in an agent chat: the agent's own sources of that kind).
 */
export const appliedFiltersSchema = new Schema(
  {
    apps: bucket,
    kb: bucket,
    recordGroups: bucket,
    records: bucket,
    recordsExact: bucket,
    // No default: only a project chat's question says whether its sources were narrowed.
    narrowed: Boolean,
    // No default: only a question limited by something not stored here says so.
    limitedFurther: Boolean,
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
    // The date bounds the turn ran with. Unset when it had none, so an older message reads back unchanged.
    createdAfter: String,
    createdBefore: String,
    modifiedAfter: String,
    modifiedBefore: String,
  },
  { _id: false },
);
