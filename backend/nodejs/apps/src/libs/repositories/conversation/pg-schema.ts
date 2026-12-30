/**
 * What the document schemas kept of a value: the document store dropped every field a schema does not name, filled the
 * defaults, and gave sub-documents of inline array schemas an id. The PostgreSQL columns hold the same shape, so an
 * answer built from a row has the same keys as one built from a document.
 */
import { TURN_DATE_KEYS } from '../../validators/turn-dates';
import { isObj, list, pick, type Obj } from './stored-shapes';

export { pick };

/** A nested object that came out empty is not stored (the document schemas minimise them). */
const nonEmpty = (o: Obj): Obj | undefined =>
  Object.keys(o).length ? o : undefined;

const FILTER_ITEM = [
  'id',
  'name',
  'nodeType',
  'connector',
  'extension',
  'mimeType',
  'mentioned',
  'picked',
  'redacted',
] as const;
const FILTER_KEYS = [
  'apps',
  'kb',
  'recordGroups',
  'records',
  'recordsExact',
] as const;

const strings = (v: unknown): string[] =>
  list(v).filter((x): x is string => typeof x === 'string');

// A list the message did not carry stays absent, as in the document schema: an absent list is "not
// narrowed" (in an agent chat, the agent's own sources of that kind), an empty one is "none of that kind".
export const shapeAppliedFilters = (v: unknown): Obj => ({
  ...Object.fromEntries(
    FILTER_KEYS.filter((k) => isObj(v) && Array.isArray(v[k])).map((k) => [
      k,
      list((v as Obj)[k]).map((i) => pick(i, FILTER_ITEM)),
    ]),
  ),
  ...(isObj(v) && typeof v.narrowed === 'boolean'
    ? { narrowed: v.narrowed }
    : {}),
  ...(isObj(v) && v.limitedFurther === true ? { limitedFurther: true } : {}),
  // Kept only when the turn sent them, as the document schemas do (no default).
  ...(isObj(v) && Array.isArray(v.people)
    ? {
        people: v.people.map((c) => ({
          roles: strings(isObj(c) ? c.roles : undefined),
          ids: strings(isObj(c) ? c.ids : undefined),
          labels: strings(isObj(c) ? c.labels : undefined),
        })),
      }
    : {}),
  // The date bounds the turn ran with, kept only when it had them (a replay must hold to them again).
  ...Object.fromEntries(
    TURN_DATE_KEYS.filter((k) => isObj(v) && typeof v[k] === 'string').map(
      (k) => [k, (v as Obj)[k]],
    ),
  ),
});

export const shapeCitationRef = (c: unknown): Obj =>
  pick(c, ['citationId', 'relevanceScore', 'excerpt', 'context']);

export const shapeFollowUp = (q: unknown): Obj =>
  pick(q, ['question', 'confidence', 'reasoning']);

export const shapeMessageMetadata = (v: unknown): Obj | null =>
  nonEmpty(
    pick(v, [
      'processingTimeMs',
      'modelVersion',
      'aiTransactionId',
      // A turn of another member copied into a fork: who said it, for the memory parts registry only.
      'partAuthorId',
      // An answer copied from another chat: whether it ran an action there. Or one a failed new try of acted.
      'ranAction',
    ]),
  ) ?? null;

export const shapeAttachment = (a: unknown): Obj =>
  pick(a, [
    'recordId',
    'recordName',
    'mimeType',
    'extension',
    'virtualRecordId',
    'source',
    'removed',
  ]);

/** The agent harness's fields of a message besides its sender and label (WP109-FU-2), as the document schema kept them. */
export function shapeHarnessFields(m: unknown): Obj | null {
  const out = pick(m, [
    'foreignTurn',
    'copied',
    'runId',
    'errorCode',
    'errorDetail',
    'errorServers',
    'truncatedBy',
    'budgetScope',
    'runOutcome',
    'notFound',
    'limits',
    'sourceRemoved',
    'earlierResults',
    'sourcesRead',
    'openCardReply',
    'sourcesGiven',
    'carriedThread',
    'memoryServable',
  ]);
  const v = isObj(m) ? m : {};
  if (Array.isArray(v.filesPutBy))
    out.filesPutBy = v.filesPutBy.map((f) =>
      pick(f, ['recordId', 'userId', 'assumed']),
    );
  if (isObj(v.errorStop))
    out.errorStop = pick(v.errorStop, ['scope', 'reason']);
  if (Array.isArray(v.answers) && v.answers.length > 0)
    out.answers = v.answers.map((a) =>
      pick(a, ['questionUuid', 'optionIds', 'text']),
    );
  if (isObj(v.answerChoices))
    out.answerChoices = {
      ...pick(v.answerChoices, ['id', 'label']),
      options: Array.isArray(v.answerChoices.options)
        ? v.answerChoices.options.map((o) => pick(o, ['id', 'recordId']))
        : [],
    };
  if (isObj(v.command)) {
    const command = pick(v.command, [
      'name',
      'version',
      'contentDigest',
      'args',
      'typed',
      'owner',
      'authorId',
      'authorFormer',
      'teamId',
      'files',
    ]);
    command.args ??= {};
    out.command = command;
  }
  return nonEmpty(out) ?? null;
}

export const shapeReference = (r: unknown): Obj =>
  pick(r, ['name', 'id', 'type', 'app', 'webUrl', 'metadata', 'redacted']);

export const shapeTool = (t: unknown): Obj =>
  pick(t, ['toolName', 'toolResult']);

export const shapeReasoning = (t: unknown): Obj =>
  pick(t, ['messageId', 'turnIndex', 'content']);

export function shapeFeedback(f: unknown): Obj {
  const v = isObj(f) ? f : {};
  const out = pick(v, [
    'isHelpful',
    'followUpQuestionsHelpful',
    'feedbackProvider',
  ]);
  const ratings = nonEmpty(
    pick(v.ratings, ['accuracy', 'relevance', 'completeness', 'clarity']),
  );
  if (ratings) out.ratings = ratings;
  out.categories = list(v.categories);
  const comments = nonEmpty(
    pick(v.comments, ['positive', 'negative', 'suggestions']),
  );
  if (comments) out.comments = comments;
  out.citationFeedback = list(v.citationFeedback).map((c) =>
    pick(c, ['citationId', 'isRelevant', 'relevanceScore', 'comment']),
  );
  out.unusedFollowUpQuestions = list(v.unusedFollowUpQuestions);
  out.source = v.source ?? 'user';
  out.timestamp = v.timestamp ?? Date.now();
  out.revisions = list(v.revisions).map((r) => ({
    ...pick(r, ['previousValues', 'updatedBy']),
    updatedFields: list(isObj(r) ? r.updatedFields : undefined),
    updatedAt: isObj(r) && r.updatedAt !== undefined ? r.updatedAt : Date.now(),
  }));
  const metrics = nonEmpty(
    pick(v.metrics, [
      'timeToFeedback',
      'userInteractionTime',
      'feedbackSessionId',
      'userAgent',
      'platform',
    ]),
  );
  if (metrics) out.metrics = metrics;
  return out;
}
