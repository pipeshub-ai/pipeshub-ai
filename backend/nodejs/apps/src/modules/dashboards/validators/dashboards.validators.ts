import { z } from 'zod';

const MAX_TILES = 12;
const noNul = (value: string): boolean =>
  !value.includes(String.fromCharCode(0));

// Checked by whoever reads it: `checkStored` before it is stored, the query service before it is counted.
const definition = z
  .unknown()
  .refine(
    (value) =>
      value !== null && typeof value === 'object' && !Array.isArray(value),
    { error: 'A dashboard definition is required' },
  );
const timezone = z.string().min(1).max(64);
const counter = z.number().int().min(0).max(2_147_483_647);

const tileId = z.string().min(1).max(32);
/** In a draft a new tile has no id: its place in the list stands for it. */
const draftTile = z.union([tileId, counter]);
const mark = z.string().min(1).max(8_192);
const id = z.string().min(1).max(64);
const how = {
  followUp: z.boolean().optional(),
  askedByPerson: z.boolean().optional(),
};

// The id in an address is not checked: one that is no id gets the answer of one that does not exist.

export const listDashboardsSchema = z.object({
  query: z
    .object({
      search: z.string().trim().max(200).refine(noNul).optional(),
      page: z.coerce.number().int().min(1).max(10_000).default(1),
      limit: z.coerce.number().int().min(1).max(100).default(20),
    })
    .strict(),
});

export const openDashboardSchema = z.object({
  query: z.object({ timezone }).strict(),
});

/** Which card of a chat the page saved from. Only the audit line reads it, and believes what the chat holds. */
const suggestedIn = z
  .object({ conversationId: id, messageId: id, proposalId: id })
  .strict()
  .optional();

export const createDashboardSchema = z.object({
  body: z.object({ definition, suggestedIn }).strict(),
});

export const saveDashboardSchema = z.object({
  body: z
    .object({
      version: counter,
      shareRevision: counter,
      definition,
      /** The share revision whose readers the owner was told of when they said yes to the change. */
      confirmAudience: counter.optional(),
      suggestedIn,
    })
    .strict(),
});

/** The version whose words the asker was shown. */
export const copyDashboardSchema = z.object({
  body: z.object({ version: counter }).strict(),
});

export const takeOutUnseenSchema = z.object({
  body: z
    .object({
      version: counter,
      shareRevision: counter,
      confirmAudience: counter.optional(),
    })
    .strict(),
});

export const restoreDashboardSchema = z.object({
  body: z
    .object({
      version: counter,
      shareRevision: counter,
      /** The version to bring back. */
      restore: counter,
      confirmAudience: counter.optional(),
    })
    .strict(),
});

/** Who is a member is asked of the store, not of the form of an id. */
const people = z.array(z.string().min(1).max(64)).min(1).max(100);

export const peopleSchema = z.object({
  body: z.object({ version: counter, shareRevision: counter, people }).strict(),
});

/** All there is to say is in the address. */
export const adminUnshareSchema = z.object({
  body: z.object({}).strict().optional(),
});

export const listSharedSchema = z.object({
  query: z
    .object({
      owner: z.string().min(1).max(64),
      page: z.coerce.number().int().min(1).max(10_000).default(1),
      limit: z.coerce.number().int().min(1).max(100).default(20),
    })
    .strict(),
});

export const resultsSchema = z.object({
  body: z
    .object({
      version: counter,
      timezone,
      tiles: z.array(tileId).min(1).max(MAX_TILES),
      pageMarks: z
        .array(z.object({ tile: tileId, mark }).strict())
        .max(MAX_TILES)
        .optional(),
      ...how,
    })
    .strict(),
});

export const snapshotSchema = z.object({
  body: z.object({ version: counter, timezone }).strict(),
});

export const previewSchema = z.object({
  body: z
    .object({
      definition,
      timezone,
      tiles: z.array(draftTile).min(1).max(MAX_TILES).optional(),
      pageMarks: z
        .array(z.object({ tile: draftTile, mark }).strict())
        .max(MAX_TILES)
        .optional(),
      ...how,
    })
    .strict(),
});

export type ListQuery = z.infer<typeof listDashboardsSchema>['query'];
export type CreateBody = z.infer<typeof createDashboardSchema>['body'];
export type SaveBody = z.infer<typeof saveDashboardSchema>['body'];
export type CopyBody = z.infer<typeof copyDashboardSchema>['body'];
export type TakeOutBody = z.infer<typeof takeOutUnseenSchema>['body'];
export type RestoreBody = z.infer<typeof restoreDashboardSchema>['body'];
export type PeopleBody = z.infer<typeof peopleSchema>['body'];
export type SharedQuery = z.infer<typeof listSharedSchema>['query'];
export type ResultsBody = z.infer<typeof resultsSchema>['body'];
export type SnapshotBody = z.infer<typeof snapshotSchema>['body'];
export type PreviewBody = z.infer<typeof previewSchema>['body'];
