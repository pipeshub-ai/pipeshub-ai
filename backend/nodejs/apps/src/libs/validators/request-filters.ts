import { z } from 'zod';
import { emailCheck, guidCheck, integerCheck } from '../utils/zod-formats';
import { PERSON_ROLES } from './person-roles';
import { turnDateFieldsSchema } from './turn-dates';
import { redactTokens } from '../../modules/agent-harness/domain/token-redaction';

/**
 * The `filters` a client may send to search and chat: the one schema the
 * enterprise-search routes and the agent harness's run admission both apply,
 * so a durable run is held to the keys a chat turn is.
 */

/**
 * An id in `filters.<key>`. The refusal names the key and the kind of id it
 * takes: a caller who sees `connector: "JIRA"` on a result will try that name.
 */
const filterIdSchema = (key: string, kind: string): z.ZodString =>
  z.string().check(guidCheck(`Each id in filters.${key} must be ${kind}`));

// Built-in named-entity kinds; mirrors EntityKind in
// backend/python/app/modules/named_entities/domain/kinds.py.
export const NAMED_ENTITY_KINDS = [
  'person',
  'person_type',
  'organization',
  'event',
  'product',
  'skill',
  'location',
  'city',
  'state',
  'country_region',
  'address',
  'date',
  'date_range',
  'date_time',
  'duration',
  'currency',
  'percentage',
  'age',
  'dimension',
  'email',
  'url',
  'phone',
  'ip',
] as const;

const finiteNumber = z.number();

const rangeChecked = <T extends z.ZodRawShape>(
  shape: T,
  low: string,
  high: string,
): z.ZodObject<T, z.core.$strict> =>
  z
    .object(shape)
    .strict()
    .superRefine((value: Record<string, unknown>, ctx) => {
      const start = value[low];
      const end = value[high];
      if (typeof start === 'number' && typeof end === 'number' && start > end) {
        ctx.addIssue({
          code: 'custom',
          message: `${low} must be less than or equal to ${high}`,
        });
      }
    });

// Epoch milliseconds, or an ISO-8601 date / date-time (a date alone is UTC midnight).
const instant = z.union([
  z.number().check(integerCheck()),
  z
    .string()
    .trim()
    .min(1)
    .transform((value, ctx) => {
      const parsed = Date.parse(value);
      if (Number.isNaN(parsed)) {
        ctx.addIssue({
          code: 'custom',
          // Non-fatal, as in zod 3: the union reports this message instead of
          // a generic "isn't valid".
          continue: true,
          message: 'must be epoch milliseconds or an ISO-8601 date',
        });
        return z.NEVER;
      }
      return parsed;
    }),
]);

/**
 * Experimental. Every constraint must hold for the same record: an amount and
 * a date match a record that mentions both, not one entity that is both.
 */
const entityFiltersSchema = z
  .object({
    kinds: z
      .array(z.string().trim().toLowerCase().pipe(z.enum(NAMED_ENTITY_KINDS)))
      .min(1)
      .max(NAMED_ENTITY_KINDS.length)
      .optional(),
    name: z
      .string()
      .trim()
      .min(1, { message: 'name must not be blank' })
      .max(256)
      .optional(),
    entityIds: z
      .array(z.string().check(guidCheck()))
      .min(1)
      .max(100)
      .optional(),
    mentionedDate: rangeChecked(
      { from: instant.optional(), to: instant.optional() },
      'from',
      'to',
    ).optional(),
    amount: rangeChecked(
      {
        min: finiteNumber.optional(),
        max: finiteNumber.optional(),
        currency: z
          .string()
          .trim()
          .toUpperCase()
          .regex(/^[A-Z]{3}$/, {
            message: 'currency must be a three-letter ISO 4217 code',
          })
          .optional(),
      },
      'min',
      'max',
    ).optional(),
    quantity: rangeChecked(
      {
        min: finiteNumber.optional(),
        max: finiteNumber.optional(),
        dimension: z
          .string()
          .trim()
          .toLowerCase()
          .regex(/^[a-z_]{1,32}$/)
          .optional(),
      },
      'min',
      'max',
    ).optional(),
    // Fractions: 0.125 is 12.5%.
    percent: rangeChecked(
      { min: finiteNumber.optional(), max: finiteNumber.optional() },
      'min',
      'max',
    ).optional(),
  })
  .strict();

/** Most ids one request may select, across every filter key. */
export const MAX_FILTER_IDS = 200;

const MAX_PEOPLE_CLAUSES = 5;
const MAX_CLAUSE_ENTRIES = 20;
const MAX_ROLES = PERSON_ROLES.length;
export const MAX_PERSON_ID_LENGTH = 256;
const MAX_EMAIL_LENGTH = 320;

/**
 * Trims ASCII whitespace only and lower-cases. `String.trim` also strips a BOM and other Unicode spaces
 * that Python's `strip` treats differently; the query service trims exactly this set.
 */
const asciiTrimLower = (value: string): string =>
  value
    .replace(/^[ \t\n\r\f\v]+|(?<![ \t\n\r\f\v])[ \t\n\r\f\v]+$/g, '')
    .toLowerCase();

const sortedUnique = (values: string[]): string[] =>
  [...new Set(values)].sort();

type PeopleClause = {
  roles: string[];
  ids?: string[];
  emails?: string[];
  self?: boolean;
};

/**
 * One `filters.people` clause: a person matches by any of its roles (OR) and by any of its
 * selectors. Values leave in the form the cache key is built from: roles, ids and emails
 * sorted and de-duplicated, `self` only when true. Mirrors `validate_people_clauses` in
 * `app/modules/retrieval/filter_schema.py`; the shared case table keeps the two equal.
 */
const peopleClauseSchema = z
  .object(
    {
      roles: z
        .array(z.string().overwrite(asciiTrimLower).pipe(z.enum(PERSON_ROLES)))
        .min(1)
        .max(MAX_ROLES)
        .refine((roles) => new Set(roles).size === roles.length, {
          message: 'roles must not repeat a role',
        }),
      ids: z
        .array(z.string().min(1).max(MAX_PERSON_ID_LENGTH))
        .min(1)
        .max(MAX_CLAUSE_ENTRIES)
        .optional(),
      emails: z
        .array(
          z
            .string()
            .overwrite(asciiTrimLower)
            .max(MAX_EMAIL_LENGTH, {
              message: `Each entry in emails must be at most ${String(MAX_EMAIL_LENGTH)} characters`,
            })
            .check(emailCheck('Each entry in emails must be an email address')),
        )
        .min(1)
        .max(MAX_CLAUSE_ENTRIES)
        .optional(),
      self: z.boolean().optional(),
    },
    {
      error: (issue) =>
        issue.code === 'unrecognized_keys'
          ? 'A people clause takes only roles, ids, emails and self'
          : undefined,
    },
  )
  .strict()
  .refine(
    (clause) =>
      clause.self === true ||
      clause.ids !== undefined ||
      clause.emails !== undefined,
    { message: 'A people clause needs ids, emails or self: true' },
  )
  .transform((clause): PeopleClause => {
    const out: PeopleClause = { roles: sortedUnique(clause.roles) };
    if (clause.ids) out.ids = sortedUnique(clause.ids);
    if (clause.emails) out.emails = sortedUnique(clause.emails);
    if (clause.self === true) out.self = true;
    return out;
  });

/** The clause as one string, for a stable order of clauses. */
const clauseKey = (clause: PeopleClause): string =>
  JSON.stringify([
    clause.roles,
    clause.ids ?? null,
    clause.emails ?? null,
    clause.self === true,
  ]);

const peopleSchema = z
  .array(peopleClauseSchema)
  .min(1)
  .max(MAX_PEOPLE_CLAUSES)
  .transform((clauses) =>
    [...clauses].sort((a, b) => {
      const left = clauseKey(a);
      const right = clauseKey(b);
      return left < right ? -1 : left > right ? 1 : 0;
    }),
  );

/**
 * Ids a filter value selects: a list counts its entries. `people` counts none: its clauses have their own bounds
 * (5 of 20 ids and 20 emails), and a refinement by person must not be refused for the sources it narrows.
 */
export const selectedIds = (key: string, value: unknown): number =>
  key !== 'people' && Array.isArray(value) ? value.length : 0;

const filtersShape = {
  apps: z
    .array(
      filterIdSchema(
        'apps',
        'a connector instance id (a UUID), not a connector type such as "JIRA". GET /api/v1/connectors/active lists them',
      ),
    )
    .optional(),
  kb: z.array(filterIdSchema('kb', 'a collection id (a UUID)')).optional(),
  entityFilters: entityFiltersSchema.optional(),
  // Reserved for the typed filter tree that will replace entityFilters.
  where: z
    .unknown()
    .refine((value) => value === undefined, {
      message: 'filters.where is not supported yet',
    })
    .optional(),
  recordGroups: z
    .array(filterIdSchema('recordGroups', 'a record group id (a UUID)'))
    .optional(),
  records: z
    .array(filterIdSchema('records', 'a record id (a UUID)'))
    .optional(),
  recordsExact: z
    .array(filterIdSchema('recordsExact', 'a record id (a UUID)'))
    .optional(),
  people: peopleSchema.optional(),
};

/** Keys a client may send in `filters` (`where` is reserved and always refused). */
export const REQUEST_FILTER_KEYS = Object.keys(filtersShape).filter(
  (key) => key !== 'where',
);

/**
 * Filter object reused across search/message/regenerate flows: whole apps
 * (`apps`, with `kb` as its older name for collections) and selections below
 * app level — record groups (with the groups nested in them), folders or
 * records (with everything under them) and single records — plus `entityFilters`. Classification
 * names (departments, topics...) are internal-only for now. A key outside this list is refused with the allowed list.
 */
/** Keys whose `null` means "not given". */
const NULL_AS_ABSENT = new Set([
  'apps',
  'kb',
  'recordGroups',
  'records',
  'recordsExact',
  'entityFilters',
]);

/**
 * `null` means "not given": JSON clients and generated SDKs send an unset field as null. A null
 * `filters`, or a null source list in it, is dropped before the schema reads it, so the request runs
 * as if the field were left out (in an agent chat: the agent's own sources). An empty list keeps its
 * meaning: nothing of that kind. Any other key keeps its null, so the schema still refuses it: a null
 * `people` (as the query service does, tests/contract/people-filter-cases.json), `where`, or a key
 * outside the list.
 */
const withoutNulls = (value: unknown): unknown => {
  if (value === null) return undefined;
  if (typeof value !== 'object' || Array.isArray(value)) return value;
  return Object.fromEntries(
    Object.entries(value as Record<string, unknown>).filter(
      ([k, v]) => v !== null || !NULL_AS_ABSENT.has(k),
    ),
  );
};

const filtersObjectSchema = z
  .object(filtersShape)
  .loose()
  .superRefine((filters, ctx) => {
    const unknown = Object.keys(filters).filter(
      (key) => !Object.prototype.hasOwnProperty.call(filtersShape, key),
    );
    if (unknown.length > 0) {
      ctx.addIssue({
        code: 'custom',
        // The keys are the client's text, echoed into the response and the logs: a pasted token stays masked (QA-14).
        message: `Unknown filter key(s): ${redactTokens(unknown.join(', '))}. Allowed keys: ${REQUEST_FILTER_KEYS.join(', ')}`,
      });
    }
  })
  .refine(
    (filters) =>
      Object.entries(filters).reduce<number>(
        (count, [key, value]) => count + selectedIds(key, value),
        0,
      ) <= MAX_FILTER_IDS,
    { message: `At most ${MAX_FILTER_IDS} ids may be selected in one request` },
  )
  .optional();

export const requestFiltersSchema = z
  .preprocess(withoutNulls, filtersObjectSchema)
  .optional();

/**
 * One Author clause as the composer shows it. `labels` are the display names the
 * client chose, so a replayed chat shows the same chips. Nothing server-side reads
 * them to resolve a person, and appliedFilters never reaches retrieval: `filters` does.
 */
const appliedPeopleClauseSchema = z.object({
  roles: z.array(z.enum(PERSON_ROLES)).max(PERSON_ROLES.length),
  ids: z.array(z.string().min(1).max(MAX_PERSON_ID_LENGTH)).max(20),
  labels: z.array(z.string().max(200)).max(20),
});

/** Rich filter node (appliedFilters) — used for display/persistence only. */
// The display fields are optional: a scope stored from an API caller's ids holds the id alone
// (stored-scope.ts), and asking again resends the stored scope as it is.
const appliedFilterNodeSchema = z.object({
  id: z.string(),
  name: z.string().optional(),
  nodeType: z.string().optional(),
  connector: z.string().optional(),
  // For the chip's file-type icon.
  extension: z.string().optional(),
  mimeType: z.string().optional(),
  // Named in the question with @, so it is shown as a chip there.
  mentioned: z.boolean().optional(),
  // For one named with @: whether it is also part of the chat's own selection, which a reopened chat goes on with.
  picked: z.boolean().optional(),
});

/**
 * `appliedFilters`: the chips a message was asked with, stored for replay. The chat routes and a
 * durable run's input hold them to the same shape and limits.
 */
export const appliedFiltersSchema = z.object({
  apps: z.array(appliedFilterNodeSchema).optional(),
  kb: z.array(appliedFilterNodeSchema).optional(),
  recordGroups: z.array(appliedFilterNodeSchema).optional(),
  records: z.array(appliedFilterNodeSchema).optional(),
  recordsExact: z.array(appliedFilterNodeSchema).optional(),
  // Project chats: whether the chat's sources were narrowed. The lists alone can't say so once a source is named.
  narrowed: z.boolean().optional(),
  people: z.array(appliedPeopleClauseSchema).max(5).optional(),
  // The date bounds the turn ran with, for the composer's chip on replay. The turn's own top-level fields are what
  // search holds to; the server stores these from them (stored-scope.ts), never the other way round.
  ...turnDateFieldsSchema,
});
