import { z } from 'zod';
import {
  PROMPT_CONTENT_MAX_LENGTH,
  PROMPT_LIST_SCOPES,
  PROMPT_PAGE_LIMIT_DEFAULT,
  PROMPT_PAGE_LIMIT_MAX,
  PROMPT_SEARCH_MAX_LENGTH,
  PROMPT_TITLE_MAX_LENGTH,
} from '../constants/constants';

/** PostgreSQL text cannot hold U+0000, so neither store takes it. */
const noNul = (value: string): boolean => !value.includes('\u0000');
const NUL_MESSAGE = 'Remove the null character';

const title = z
  .string()
  .trim()
  .min(1, { message: 'A title is required' })
  .max(PROMPT_TITLE_MAX_LENGTH, {
    message: `A title can have at most ${String(PROMPT_TITLE_MAX_LENGTH)} characters`,
  })
  .refine(noNul, { message: NUL_MESSAGE });

/** Kept exactly as typed: leading spaces and indentation are part of a prompt. */
const content = z
  .string()
  .max(PROMPT_CONTENT_MAX_LENGTH, {
    message: `A prompt can have at most ${String(PROMPT_CONTENT_MAX_LENGTH)} characters`,
  })
  .refine((value) => value.trim().length > 0, {
    message: 'The prompt text is required',
  })
  .refine(noNul, { message: NUL_MESSAGE });

const idParams = z.object({
  promptId: z
    .string()
    .regex(/^[0-9a-fA-F]{24}$/, { message: 'Invalid prompt ID format' }),
});

// `strict`: orgId, createdBy and visibility are refused, not silently dropped.
export const createPromptSchema = z.object({
  body: z.object({ title, content }).strict(),
});

export const updatePromptSchema = z.object({
  params: idParams,
  body: z
    .object({ title: title.optional(), content: content.optional() })
    .strict()
    .refine((b) => b.title !== undefined || b.content !== undefined, {
      message: 'Nothing to update',
    }),
});

export const promptIdSchema = z.object({ params: idParams });

export const listPromptsSchema = z.object({
  query: z
    .object({
      scope: z.enum(PROMPT_LIST_SCOPES).default('mine'),
      search: z
        .string()
        .trim()
        .max(PROMPT_SEARCH_MAX_LENGTH)
        .refine(noNul, { message: NUL_MESSAGE })
        .optional(),
      page: z.coerce.number().int().min(1).max(10_000).default(1),
      limit: z.coerce
        .number()
        .int()
        .min(1)
        .max(PROMPT_PAGE_LIMIT_MAX)
        .default(PROMPT_PAGE_LIMIT_DEFAULT),
    })
    .strict(),
});
