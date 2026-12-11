import { currentOrgContext, getCurrentOrgId } from '../../context/orgContext';
import { InternalServerError } from '../../errors/http.errors';

/**
 * The org a MongoDB read or write of a conversation is pinned to, as PostgreSQL's unit of work pins its SQL
 * (`org_id = $1`): the org the caller names, else the bound one. With neither (or only a system context) it throws.
 * A named org other than the bound one is refused, as `assertOrg` refuses it.
 */
export function orgOfCall(named?: string | { toString(): string }): string {
  if (named === undefined) return currentOrgContext().orgId as string;
  // A caller's org can be a stored ObjectId at run time, whatever its declared type.
  const org = String(named);
  const bound = getCurrentOrgId();
  if (bound !== undefined && bound !== org) {
    throw new InternalServerError(
      'the organisation of the call differs from the one the unit of work runs as',
    );
  }
  return org;
}
