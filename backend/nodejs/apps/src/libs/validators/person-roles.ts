/**
 * The roles a person can hold on a record. The query service's list is
 * `app/modules/retrieval/person_roles.py`; a contract test pins the two together.
 */
export const PERSON_ROLES = [
  'assignee',
  'reporter',
  'creator',
  'author',
  'owner',
  'editor',
  'shared_with',
  'reviewer',
  'recipient',
  'lead',
  'mentioned',
  'involved',
  'commenter',
] as const;

export type PersonRole = (typeof PERSON_ROLES)[number];

/**
 * The roles the agent tools offer: every role but one no connector writes yet,
 * as the query service's `OFFERED_ROLE_NAMES`; the same contract test pins it.
 */
export const OFFERED_PERSON_ROLES = PERSON_ROLES.filter(
  (role): role is Exclude<PersonRole, 'commenter'> => role !== 'commenter',
) as [Exclude<PersonRole, 'commenter'>, ...Exclude<PersonRole, 'commenter'>[]];
