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
] as const;

export type PersonRole = (typeof PERSON_ROLES)[number];
