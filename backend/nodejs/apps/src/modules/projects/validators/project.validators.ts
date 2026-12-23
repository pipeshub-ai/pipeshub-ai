import { z } from 'zod';
import {
  PROJECT_CHAT_SHARING_VALUES,
  PROJECT_DESCRIPTION_MAX_LENGTH,
  PROJECT_INSTRUCTIONS_MAX_LENGTH,
  PROJECT_MEMBER_ROLE_VALUES,
  PROJECT_MEMBERS_BATCH_MAX,
  PROJECT_NAME_MAX_LENGTH,
  PROJECT_PRINCIPAL_TYPE_VALUES,
  PROJECT_SCOPE_MAX_IDS,
  PROJECT_TOOLS_MAX,
  PROJECT_VISIBILITY_VALUES,
} from '../constants/constants';
import { isSourceHandle } from '../utils/saved-source-names';

const OBJECT_ID_REGEX = /^[0-9a-fA-F]{24}$/;
const objectId = (label: string): z.ZodString =>
  z.string().regex(OBJECT_ID_REGEX, { message: `Invalid ${label} format` });

/**
 * Team ids come from the graph, not Mongo: a UUID, or `all_<orgId>` for the
 * synthetic every-member team. A user id is always an ObjectId.
 */
const TEAM_ID_REGEX =
  /^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|all_[0-9a-fA-F]{24})$/;
const PRINCIPAL_ID_REGEX = new RegExp(
  `${OBJECT_ID_REGEX.source}|${TEAM_ID_REGEX.source}`,
);
const principalIdSchema = (label: string): z.ZodString =>
  z.string().regex(PRINCIPAL_ID_REGEX, { message: `Invalid ${label} format` });

/**
 * A user row needs an ObjectId and a team row a team id. Runs even when other
 * fields failed (`when`), so a bad id is still reported beside a bad role.
 */
function principalMatchesType(
  label: string,
  read: (value: unknown) => { id: unknown; type: unknown },
  path: (string | number)[],
): readonly [
  (value: unknown, ctx: z.RefinementCtx) => void,
  { when: () => boolean },
] {
  return [
    (value: unknown, ctx: z.RefinementCtx) => {
      // Runs even when the row failed its object check; a null row has no id.
      if (value === null || typeof value !== 'object') return;
      const { id, type } = read(value);
      if (typeof id !== 'string' || !PRINCIPAL_ID_REGEX.test(id)) return;
      const pattern = type === 'team' ? TEAM_ID_REGEX : OBJECT_ID_REGEX;
      if (!pattern.test(id)) {
        ctx.addIssue({
          code: 'invalid_format',
          format: 'regex',
          pattern: pattern.source,
          // Zod prefixes the path in place, so each issue needs its own copy.
          path: [...path],
          message: `Invalid ${label} format`,
          input: id,
        });
      }
    },
    { when: () => true },
  ] as const;
}

const pageSchema = z.preprocess(
  (arg) => (arg === undefined || arg === '' ? undefined : Number(arg)),
  z.number().int({ message: 'page must be a whole number' }).min(1).default(1),
);
const limitSchema = z.preprocess(
  (arg) => (arg === undefined || arg === '' ? undefined : Number(arg)),
  z
    .number()
    .int({ message: 'limit must be a whole number' })
    .min(1)
    .max(100)
    .default(20),
);

/**
 * The color is rendered into a style prop, so only a plain color value is
 * stored: a hex code, a CSS color keyword, or a theme variable reference.
 */
const COLOR_REGEX =
  /^(#[0-9a-fA-F]{3,4}|#[0-9a-fA-F]{6}|#[0-9a-fA-F]{8}|[a-zA-Z]{1,30}|var\(--[a-zA-Z0-9-]{1,40}\))$/;

const appOrKbIdSchema = z.string().min(1).max(200);

/**
 * What a project may search: whole apps and collections (`apps`, `kb`), and
 * record groups, folders or records with everything under them.
 */
const knowledgeScopeLists = z.object({
  apps: z.array(appOrKbIdSchema).optional(),
  kb: z.array(appOrKbIdSchema).optional(),
  recordGroups: z.array(appOrKbIdSchema).optional(),
  records: z.array(appOrKbIdSchema).optional(),
});
const TOO_MANY_SOURCES = {
  message: `A project may list at most ${PROJECT_SCOPE_MAX_IDS} sources`,
};
const knowledgeScopeSchema = knowledgeScopeLists
  .refine(
    (scope) =>
      Object.values(scope).flatMap((ids) => ids ?? []).length <=
      PROJECT_SCOPE_MAX_IDS,
    TOO_MANY_SOURCES,
  )
  .optional();

/**
 * An edit sends back what it was given, and a read can hold more stand-ins than a project may list: it has one for each
 * source of the display lists too. So they are not counted here; the save counts what is to be stored (`sourcesToSave`).
 */
const updatedKnowledgeScopeSchema = knowledgeScopeLists
  .refine(
    (scope) =>
      Object.values(scope)
        .flatMap((ids) => ids ?? [])
        .filter((id) => !isSourceHandle(id)).length <= PROJECT_SCOPE_MAX_IDS,
    TOO_MANY_SOURCES,
  )
  .optional();

/** Tool fullName, same format the composer sends as `agentStreamTools` (toolset + MCP tools). */
const toolFullNameSchema = z.string().min(1).max(200);
const toolsSchema = z.array(toolFullNameSchema).max(PROJECT_TOOLS_MAX).optional();

/**
 * One entry of the display mirror. The store requires id, name and node type,
 * so an empty one is refused here rather than failing at save; the connector
 * name is for the icon only and may be unknown.
 */
const appliedFilterNodeSchema = z.object({
  id: z.string().min(1, { message: 'Id is required.' }),
  name: z.string().min(1, { message: 'Name is required.' }),
  nodeType: z.string().min(1, { message: 'Node type is required.' }),
  connector: z.string(),
});

const appliedFiltersSchema = z
  .object({
    apps: z.array(appliedFilterNodeSchema).optional(),
    kb: z.array(appliedFilterNodeSchema).optional(),
    recordGroups: z.array(appliedFilterNodeSchema).optional(),
    records: z.array(appliedFilterNodeSchema).optional(),
  })
  .optional();

/**
 * An edit sends back the sources it was given. A source the editor can't open came as a stand-in without a name, so an
 * empty name is accepted here; the save keeps what is stored (`sourcesToSave`), and refuses a new source without a
 * name (`keepSavedSourceNames`).
 */
const updatedAppliedFilterNodeSchema = appliedFilterNodeSchema.extend({
  name: z.string(),
});

const updatedAppliedFiltersSchema = z
  .object({
    apps: z.array(updatedAppliedFilterNodeSchema).optional(),
    kb: z.array(updatedAppliedFilterNodeSchema).optional(),
    recordGroups: z.array(updatedAppliedFilterNodeSchema).optional(),
    records: z.array(updatedAppliedFilterNodeSchema).optional(),
  })
  .optional();

/**
 * Zod's `max` counts code points, but the Mongo schema's `maxlength` (and the
 * browser's `maxLength`) count UTF-16 units, so text with emoji near the limit
 * passed here and then failed the save with a 500. Count the way the schema does.
 */
function maxUtf16(max: number): (value: string, ctx: z.RefinementCtx) => void {
  return (value, ctx) => {
    if (value.length > max) {
      ctx.addIssue({
        code: 'too_big',
        origin: 'string',
        maximum: max,
        inclusive: true,
        input: value,
      });
    }
  };
}

const projectBodyFieldsSchema = {
  name: z
    .string()
    .trim()
    .min(1, { message: 'Project name is required' })
    .max(PROJECT_NAME_MAX_LENGTH)
    .superRefine(maxUtf16(PROJECT_NAME_MAX_LENGTH)),
  description: z
    .string()
    .max(PROJECT_DESCRIPTION_MAX_LENGTH)
    .superRefine(maxUtf16(PROJECT_DESCRIPTION_MAX_LENGTH))
    .optional(),
  icon: z.string().max(100).optional(),
  color: z
    .string()
    .max(50)
    .regex(COLOR_REGEX, {
      message: 'Color must be a hex code, a CSS color name or a theme variable',
    })
    .optional(),
  instructions: z
    .string()
    .max(PROJECT_INSTRUCTIONS_MAX_LENGTH)
    .superRefine(maxUtf16(PROJECT_INSTRUCTIONS_MAX_LENGTH))
    .optional(),
  knowledgeScope: knowledgeScopeSchema,
  appliedFilters: appliedFiltersSchema,
  tools: toolsSchema,
};

export const createProjectSchema = z.object({
  body: z.object(projectBodyFieldsSchema),
});

export const updateProjectSchema = z.object({
  params: z.object({ projectId: objectId('project ID') }),
  body: z
    .object({
      ...projectBodyFieldsSchema,
      knowledgeScope: updatedKnowledgeScopeSchema,
      appliedFilters: updatedAppliedFiltersSchema,
      // As many as a read can hold stand-ins, which has no bound of its own.
      removeSources: z.array(appOrKbIdSchema).optional(),
      removeTools: toolsSchema,
      visibility: z.enum(PROJECT_VISIBILITY_VALUES).optional(),
      chatSharing: z.enum(PROJECT_CHAT_SHARING_VALUES).optional(),
    })
    .partial(),
});

export const projectIdParamsSchema = z.object({
  params: z.object({ projectId: objectId('project ID') }),
});

/** The janitor's purge of one organisation's deleted projects (the org is the token's). Times are epoch ms. */
export const purgeDeletedProjectsSchema = z.object({
  body: z
    .object({
      deletedBefore: z.number().int().nonnegative(),
      deletedSince: z.number().int().nonnegative().nullable().default(null),
      limit: z.number().int().min(1).max(200).default(50),
      dryRun: z.boolean().default(false),
    })
    .strict(),
});

export const listProjectsQuerySchema = z.object({
  query: z.object({
    page: pageSchema,
    limit: limitSchema,
    search: z.string().max(200).optional(),
    scope: z.enum(['mine', 'shared', 'all']).optional().default('mine'),
    includeArchived: z
      .enum(['true', 'false'])
      .optional()
      .transform((v) => v === 'true'),
    isArchived: z
      .enum(['true', 'false'])
      .optional()
      .transform((v) => (v === undefined ? undefined : v === 'true')),
  }),
});

export const listProjectConversationsQuerySchema = z.object({
  params: z.object({ projectId: objectId('project ID') }),
  query: z.object({
    page: pageSchema,
    limit: limitSchema,
    /** One section of the project's sidebar; unset lists both. */
    section: z.enum(['shared', 'own']).optional(),
  }),
});

export const upsertProjectMembersSchema = z.object({
  params: z.object({ projectId: objectId('project ID') }),
  body: z.object({
    members: z
      .array(
        z
          .object({
            principalId: principalIdSchema('principal ID'),
            principalType: z.enum(PROJECT_PRINCIPAL_TYPE_VALUES).optional(),
            role: z.enum(PROJECT_MEMBER_ROLE_VALUES),
          })
          .superRefine(
            ...principalMatchesType(
              'principal ID',
              (member) => {
                const m = member as {
                  principalId?: unknown;
                  principalType?: unknown;
                };
                return { id: m.principalId, type: m.principalType };
              },
              ['principalId'],
            ),
          ),
      )
      .min(1, { message: 'At least one member is required' })
      .max(PROJECT_MEMBERS_BATCH_MAX, {
        message: `At most ${PROJECT_MEMBERS_BATCH_MAX} members may be updated per request`,
      })
      // Two rows for one principal used to save whichever came last, silently.
      .superRefine((members, ctx) => {
        const seen = new Set<string>();
        members.forEach((member, index) => {
          const key = `${member.principalType ?? 'user'}:${member.principalId}`;
          if (seen.has(key)) {
            ctx.addIssue({
              code: 'custom',
              path: [index, 'principalId'],
              message: 'Each member may appear only once per request',
              input: member.principalId,
            });
          }
          seen.add(key);
        });
      }),
  }),
});

export const removeProjectMemberParamsSchema = z
  .object({
    params: z.object({
      projectId: objectId('project ID'),
      memberUserId: principalIdSchema('member ID'),
    }),
    query: z.object({
      principalType: z.enum(PROJECT_PRINCIPAL_TYPE_VALUES).optional(),
    }),
  })
  .superRefine(
    ...principalMatchesType(
      'member ID',
      (request) => {
        const r = request as {
          params?: { memberUserId?: unknown };
          query?: { principalType?: unknown };
        };
        return { id: r.params?.memberUserId, type: r.query?.principalType };
      },
      ['params', 'memberUserId'],
    ),
  );
