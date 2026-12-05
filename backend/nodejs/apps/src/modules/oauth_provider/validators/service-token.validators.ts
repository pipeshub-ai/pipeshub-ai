import { z } from 'zod';
import { knowledgeLimitSchema, mongoIdRegex } from './oauth.validators';
import { SERVICE_TOKEN_MAX_EXPIRY_DAYS } from '../services/service-token.service';
import { integerCheck } from '../../../libs/utils/zod-formats';

export const createServiceTokenSchema = z.object({
  body: z.object({
    serviceAccountId: z
      .string()
      .regex(mongoIdRegex, 'Invalid service account ID'),
    name: z.string().trim().min(1).max(100),
    // Required, and required to be non-empty. Unlike a personal access token,
    // omitting scopes here is not a shorthand for granting all of them.
    scopes: z.array(z.string()).min(1, 'Choose at least one scope'),
    expiryDays: z
      .number()
      .check(integerCheck())
      .min(1)
      .max(SERVICE_TOKEN_MAX_EXPIRY_DAYS)
      .optional(),
    // Absent: everything the service account can see.
    knowledgeLimit: knowledgeLimitSchema.optional(),
  }),
});

export const updateServiceTokenKnowledgeLimitSchema = z.object({
  params: z.object({
    tokenId: z.string().regex(mongoIdRegex, 'Invalid token ID'),
  }),
  query: z.object({
    serviceAccountId: z
      .string()
      .regex(mongoIdRegex, 'Invalid service account ID'),
  }),
  body: z.object({
    // Required, and null spelled out, so a body that forgets it never widens a token.
    knowledgeLimit: knowledgeLimitSchema.nullable(),
  }),
});

export const listServiceTokensQuerySchema = z.object({
  query: z.object({
    serviceAccountId: z
      .string()
      .regex(mongoIdRegex, 'Invalid service account ID'),
  }),
});

export const revokeServiceTokenSchema = z.object({
  params: z.object({
    tokenId: z.string().regex(mongoIdRegex, 'Invalid token ID'),
  }),
  query: z.object({
    serviceAccountId: z
      .string()
      .regex(mongoIdRegex, 'Invalid service account ID'),
  }),
});

// What the knowledge hub's own browse route takes passes through untouched;
// only the account to browse as is checked here.
const browseAsQuery = z.looseObject({
  serviceAccountId: z
    .string()
    .regex(mongoIdRegex, 'Invalid service account ID'),
});

export const browseKnowledgeHubAsSchema = z.object({
  query: browseAsQuery,
});

export const browseKnowledgeHubChildrenAsSchema = z.object({
  params: z.object({
    parentType: z.string().min(1).max(64),
    parentId: z.string().min(1).max(200),
  }),
  query: browseAsQuery,
});
