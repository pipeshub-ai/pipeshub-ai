/**
 * With HIDE_EMAIL=true no read of other users carries their email: the single read, the
 * directory list and the bulk lookup alike, or the list would give away what the single read hides.
 */
export function withoutHiddenEmail<T extends object>(user: T): T {
  if (process.env.HIDE_EMAIL !== 'true') return user;
  const { email: _email, ...rest } = user as T & { email?: unknown };
  return rest as T;
}

/**
 * A person's personal instructions are their own free text: a read of someone else's record never carries them,
 * whoever asks (an admin included). `_id` (Mongo) or `id` names the record; `callerId` is the signed-in user.
 */
export function withoutOthersInstructions<T extends object>(
  user: T,
  callerId: unknown,
): T {
  const record = user as T & {
    _id?: unknown;
    userId?: unknown;
    personalInstructions?: unknown;
  };
  if (record.personalInstructions === undefined) return user;
  const lower = (v: unknown): string | undefined =>
    typeof v === 'string' ? v.toLowerCase() : undefined;
  const caller = lower(callerId);
  if (
    caller !== undefined &&
    [record._id, record.userId].some((id) => lower(id) === caller)
  ) {
    return user;
  }
  const { personalInstructions: _personalInstructions, ...rest } = record;
  return rest as T;
}
