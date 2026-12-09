import type { UserKind } from '../schema/service-account.rules';
import { getUserRepository } from '../../../libs/repositories/user';
import { isValidId } from '../../../libs/repositories/ids';

export interface DirectoryUser {
  userId: string;
  displayName: string;
  email?: string;
  /** The name parts a picker matches typed text against. */
  firstName?: string;
  middleName?: string;
  lastName?: string;
  fullName?: string;
  kind: UserKind;
  isDisabled: boolean;
}

export interface DisplayNameOptions {
  /** Default true. False leaves a user with no name as '' so an address never lands in an email or other outbound text. */
  emailFallback?: boolean;
}

export interface IUserDirectory {
  /** Maps every valid requested id to its display name; '' when the user is not in the org. */
  displayNames(
    orgId: string,
    userIds: readonly string[],
    options?: DisplayNameOptions,
  ): Promise<ReadonlyMap<string, string>>;
  findByIds(
    orgId: string,
    userIds: readonly string[],
  ): Promise<readonly DirectoryUser[]>;
  /**
   * Active human members of the org whose first, middle or last name, any word of the full name, or
   * email starts with every whitespace-separated token of `q`, best match first (`compareSearchHits`).
   * Never another org's, disabled, deleted or service users.
   */
  searchOrgMembers(
    orgId: string,
    q: string,
    limit: number,
  ): Promise<readonly DirectoryUser[]>;
  /**
   * The first `limit` active human members of the org by full name, leaving out `excludeUserIds`: who a bare `@`
   * offers when the caller has no one recent, from the people `searchOrgMembers` may return. Absent, none are offered.
   */
  listOrgMembers?(
    orgId: string,
    limit: number,
    excludeUserIds?: readonly string[],
  ): Promise<readonly DirectoryUser[]>;
}

export const USER_SEARCH_MAX_TOKENS = 5;
export const USER_SEARCH_MAX_TOKEN_LENGTH = 64;

/** The query's tokens, lowercased, capped in number and length. */
export function searchTokens(q: string): string[] {
  return q
    .toLowerCase()
    .split(/\s+/u)
    .filter((t) => t !== '')
    .slice(0, USER_SEARCH_MAX_TOKENS)
    .map((t) => t.slice(0, USER_SEARCH_MAX_TOKEN_LENGTH));
}

interface NameFields {
  fullName?: string;
  firstName?: string;
  middleName?: string;
  lastName?: string;
  email?: string;
}

/** Same rule as `searchOrgMembers`, for people already at hand: every token prefixes some name part, full-name word or the email. */
export function matchesSearchTokens(
  user: NameFields,
  tokens: readonly string[],
): boolean {
  const prefixes = [
    user.firstName,
    user.middleName,
    user.lastName,
    user.email,
    ...(user.fullName ?? '').split(/\s+/u),
  ].map((v) => (v ?? '').toLowerCase());
  return tokens.every((t) => prefixes.some((p) => p !== '' && p.startsWith(t)));
}

/** How the first typed token matches, best first. Later tokens only have to match somewhere. */
export const SEARCH_RANK = {
  exactFirstName: 0,
  firstName: 1,
  nameWord: 2,
  other: 3,
} as const;

const lower = (v: string | undefined): string => (v ?? '').toLowerCase();

/** A first name is `firstName`, or the first word of `fullName` for people without one. */
export function searchRank(
  user: NameFields,
  tokens: readonly string[],
): number {
  const token = tokens[0];
  if (token === undefined) return SEARCH_RANK.other;
  const words = lower(user.fullName)
    .split(/\s+/u)
    .filter((w) => w !== '');
  const firsts = [lower(user.firstName), words[0] ?? ''].filter(
    (w) => w !== '',
  );
  if (firsts.includes(token)) return SEARCH_RANK.exactFirstName;
  if (firsts.some((w) => w.startsWith(token))) return SEARCH_RANK.firstName;
  const names = [lower(user.middleName), lower(user.lastName), ...words];
  if (names.some((w) => w !== '' && w.startsWith(token))) {
    return SEARCH_RANK.nameWord;
  }
  return SEARCH_RANK.other;
}

/** First-name matches (exact before prefix), then any other name word, then the rest (an email match), each alphabetical. */
export function compareSearchHits(
  tokens: readonly string[],
): (a: DirectoryUser, b: DirectoryUser) => number {
  return (a, b) =>
    searchRank(a, tokens) - searchRank(b, tokens) ||
    a.displayName.localeCompare(b.displayName) ||
    a.userId.localeCompare(b.userId);
}

export function displayNameOf(
  user: {
    fullName?: string;
    firstName?: string;
    lastName?: string;
    email?: string;
  },
  options: DisplayNameOptions = {},
): string {
  const fullName = user.fullName?.trim();
  if (fullName) return fullName;
  const parts = [user.firstName, user.lastName]
    .filter((part): part is string => Boolean(part?.trim()))
    .join(' ')
    .trim();
  if (parts) return parts;
  return options.emailFallback === false ? '' : (user.email?.trim() ?? '');
}

function validUniqueIds(userIds: readonly string[]): string[] {
  return [...new Set(userIds)].filter(isValidId);
}

const toDirectoryUser = (user: {
  _id: { toString(): string };
  fullName?: string;
  firstName?: string;
  middleName?: string;
  lastName?: string;
  email?: string;
  kind?: UserKind;
  isDisabled?: boolean;
}): DirectoryUser => ({
  userId: user._id.toString(),
  displayName: displayNameOf(user),
  ...(user.email ? { email: user.email } : {}),
  ...(user.firstName ? { firstName: user.firstName } : {}),
  ...(user.middleName ? { middleName: user.middleName } : {}),
  ...(user.lastName ? { lastName: user.lastName } : {}),
  ...(user.fullName ? { fullName: user.fullName } : {}),
  kind: user.kind ?? 'human',
  isDisabled: user.isDisabled === true,
});

/** Reads through the user repository, so it serves either document store (the name predates that). */
export class MongoUserDirectory implements IUserDirectory {
  async displayNames(
    orgId: string,
    userIds: readonly string[],
    options: DisplayNameOptions = {},
  ): Promise<ReadonlyMap<string, string>> {
    const ids = validUniqueIds(userIds);
    const names = new Map<string, string>(ids.map((id) => [id, '']));
    if (ids.length === 0) return names;

    const users = await getUserRepository().listNamesByIds(orgId, ids);
    for (const user of users) {
      names.set(user._id, displayNameOf(user, options));
    }
    return names;
  }

  async findByIds(
    orgId: string,
    userIds: readonly string[],
  ): Promise<readonly DirectoryUser[]> {
    const ids = validUniqueIds(userIds);
    if (ids.length === 0) return [];
    return (await getUserRepository().listLiveByIds(orgId, ids)).map(
      toDirectoryUser,
    );
  }

  async searchOrgMembers(
    orgId: string,
    q: string,
    limit: number,
  ): Promise<readonly DirectoryUser[]> {
    const tokens = searchTokens(q);
    if (tokens.length === 0 || limit <= 0 || !isValidId(orgId)) {
      return [];
    }
    // Fills `limit` tier by tier, so a weaker match that sorts first alphabetically never takes a stronger one's place.
    const found: DirectoryUser[] = [];
    for (const tier of [0, 1, 2] as const) {
      const users = await getUserRepository().searchActiveMembers(
        orgId,
        tokens,
        {
          tier,
          excludeIds: found.map((u) => u.userId),
          limit: limit - found.length,
        },
      );
      found.push(...users.map(toDirectoryUser));
      if (found.length >= limit) break;
    }
    return found.sort(compareSearchHits(tokens));
  }

  async listOrgMembers(
    orgId: string,
    limit: number,
    excludeUserIds: readonly string[] = [],
  ): Promise<readonly DirectoryUser[]> {
    if (limit <= 0 || !isValidId(orgId)) return [];
    // Only people the caller can recognise before typing: those who have joined and have a name. An invitee has not
    // signed in yet and the bulk invite stores no name, so a few invites would take every slot. Anyone left out is
    // still found by typing their name or email.
    const users = await getUserRepository().listNamedActiveMembers(
      orgId,
      limit,
      validUniqueIds(excludeUserIds),
    );
    return users.map(toDirectoryUser);
  }
}
