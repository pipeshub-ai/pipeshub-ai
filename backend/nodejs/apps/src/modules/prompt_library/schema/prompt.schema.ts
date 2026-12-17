import mongoose, { Schema, Types } from 'mongoose';
import {
  PROMPT_CONTENT_MAX_LENGTH,
  PROMPT_TITLE_MAX_LENGTH,
  PROMPT_VISIBILITY_VALUES,
} from '../constants/constants';

export interface IPromptDocument {
  orgId: Types.ObjectId;
  createdBy: Types.ObjectId;
  title: string;
  content: string;
  visibility: 'private' | 'org';
  createdAt: Date;
  updatedAt: Date;
}

const promptSchema = new Schema<IPromptDocument>(
  {
    orgId: { type: Schema.Types.ObjectId, required: true },
    createdBy: { type: Schema.Types.ObjectId, required: true },
    title: { type: String, required: true, maxlength: PROMPT_TITLE_MAX_LENGTH },
    content: {
      type: String,
      required: true,
      maxlength: PROMPT_CONTENT_MAX_LENGTH,
    },
    visibility: {
      type: String,
      enum: PROMPT_VISIBILITY_VALUES,
      default: 'private',
      required: true,
    },
  },
  { timestamps: true, versionKey: false },
);

// "My prompts" and "Org prompts", newest first.
promptSchema.index({ orgId: 1, createdBy: 1, updatedAt: -1 });
promptSchema.index({ orgId: 1, visibility: 1, updatedAt: -1 });

export const Prompt = mongoose.model<IPromptDocument>(
  'prompt',
  promptSchema,
  'prompts',
);
