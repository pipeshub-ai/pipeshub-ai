import { currentOrgContext } from '../../context/orgContext';
import { InternalServerError } from '../../errors/http.errors';

/**
 * The org a MongoDB read or write of a conversation is pinned to, as PostgreSQL's unit of work pins its SQL
 * (`org_id = $1`): always the bound org. With none bound, or only a system context, it throws (`MissingOrgContext`,
 * `SystemContextNotAllowed`), as the unit of work does. A named org other than the bound one is refused, as
 * `assertOrg` refuses it.
 */
export function orgOfCall(named?: string | { toString(): string }): string {
  const bound = currentOrgContext().orgId as string;
  // A caller's org can be a stored ObjectId at run time, whatever its declared type.
  if (named !== undefined && String(named) !== bound) {
    throw new InternalServerError(
      'the organisation of the call differs from the one the unit of work runs as',
    );
  }
  return bound;
}
