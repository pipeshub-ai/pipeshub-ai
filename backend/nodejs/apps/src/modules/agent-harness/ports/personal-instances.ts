/**
 * A user's or org's personal toolset instances and MCP servers (main #4324),
 * which the connectors service keeps in the config store with their
 * sign-ins, tool rules and owner pointers (C-14 PRINCIPAL_DATA_STORES
 * `personalInstances`). Deleting an org erases them first; deleting a user
 * erases them once the user is removed, and a hook that throws is run again
 * by the next delete of that user.
 */
export interface PersonalInstanceEraser {
  /** How many personal toolset instances of the user went. */
  eraseUser(orgId: string, userId: string): Promise<number>;
  /** How many personal toolset instances of the org's members went. */
  eraseOrg(orgId: string): Promise<number>;
  /** Throws when the service that keeps them does not answer; changes nothing. */
  assertAnswers?(): Promise<void>;
}

export const PERSONAL_INSTANCE_ERASER = 'AgentHarnessPersonalInstanceEraser';
