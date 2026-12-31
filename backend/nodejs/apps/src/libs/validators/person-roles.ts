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
 * The roles the agent tools offer: every role some connector writes, as the
 * query service's `OFFERED_ROLE_NAMES`; the same contract test pins it. A role
 * no connector writes yet is left out here by name (`role !== '...'`).
 */
export const OFFERED_PERSON_ROLES = [...PERSON_ROLES] as [
  PersonRole,
  ...PersonRole[],
];
