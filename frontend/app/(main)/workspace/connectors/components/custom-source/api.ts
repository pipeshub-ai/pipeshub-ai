import { apiClient } from '@/lib/api';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import { ConnectorsApi } from '../../api';

/** The stored connector `type` of a custom source: content is pushed into it, nothing syncs it. */
export const CUSTOM_SOURCE_TYPE = 'Custom Source';

export interface IngestCredential {
  clientId: string;
  createdAt: string;
  lastUsedAt: string | null;
}

/** The only answer that ever carries the secret: keep it out of caches, stores, addresses and logs. */
export interface NewIngestCredential {
  clientId: string;
  clientSecret: string;
  createdAt: string;
}

export interface IngestProblem {
  entity: string;
  id: string;
  code: string;
  message: string;
  at: string;
}

/** A full sync that waits for an admin: nothing of it has been removed. */
export interface HeldSync {
  holdId: string;
  reason: string;
  notSeen: { items: number; containers: number; groups: number };
  badIds?: string[];
}

export interface HeldEmail {
  email: string;
  /** The account that had this address was removed or changed it: nobody gets its access until an admin confirms. */
  released: boolean;
  /** Which account was listed: sent back with a confirmation, so that a later one is never confirmed unseen. */
  seen: string;
}

export interface Page<T> {
  items: T[];
  nextCursor: string | null;
}

const admin = (sourceId: string) => `/api/v1/connectors/${encodeURIComponent(sourceId)}/ingest-admin`;
/** Every screen says its own failure in place, so none raises the shared toast. */
const QUIET = { suppressErrorToast: true } as const;

async function page<T>(url: string, key: string, cursor: string | null): Promise<Page<T>> {
  const { data } = await apiClient.get<Record<string, unknown>>(url, {
    params: cursor ? { cursor } : undefined,
    ...QUIET,
  });
  const items = data?.[key];
  // Anything else is not an empty list: showing "nothing wrong" for it would hide a problem.
  if (!Array.isArray(items)) throw new Error(`custom source: no ${key} in the answer`);
  return { items: items as T[], nextCursor: typeof data.nextCursor === 'string' ? data.nextCursor : null };
}

export const CustomSourceApi = {
  async create(name: string): Promise<string> {
    const data = (await ConnectorsApi.createConnectorInstance({
      connectorType: CUSTOM_SOURCE_TYPE,
      instanceName: name,
      scope: 'team',
      authType: 'NONE',
      config: { auth: {} },
    }, QUIET)) as { connector?: { connectorId?: string; _key?: string } } | undefined;
    const id = data?.connector?.connectorId ?? data?.connector?._key;
    if (!id) throw new Error('custom source: create answered without an id');
    return id;
  },

  async listCredentials(sourceId: string): Promise<IngestCredential[]> {
    const { data } = await apiClient.get<{ credentials?: IngestCredential[] }>(`${admin(sourceId)}/credentials`, QUIET);
    if (!Array.isArray(data?.credentials)) throw new Error('custom source: no credentials in the answer');
    return data.credentials;
  },

  /** Also renews: a source has one credential, so a new one stops the old one at once. */
  async createCredential(sourceId: string): Promise<NewIngestCredential> {
    const { data } = await apiClient.post<NewIngestCredential>(`${admin(sourceId)}/credentials`, undefined, QUIET);
    if (!data?.clientId || !data.clientSecret) throw new Error('custom source: no credential in the answer');
    return data;
  },

  async revokeCredential(sourceId: string, clientId: string): Promise<void> {
    await apiClient.delete(`${admin(sourceId)}/credentials/${encodeURIComponent(clientId)}`, QUIET);
  },

  problems: (sourceId: string, cursor: string | null) =>
    page<IngestProblem>(`${admin(sourceId)}/problems`, 'problems', cursor),

  /** The full sync that waits for an admin, and whether the last one failed. */
  async fullSync(sourceId: string): Promise<{ hold: HeldSync | null; failed: boolean }> {
    const { data } = await apiClient.get<{ held?: { hold?: HeldSync } | null; failed?: object | null }>(
      `${admin(sourceId)}/full-sync`,
      QUIET,
    );
    const hold = data?.held?.hold;
    return { hold: hold?.holdId && hold.notSeen ? hold : null, failed: !!data?.failed };
  },

  /** The full sync's state after the decision; `stopped`: the source changed meanwhile, and it removes nothing. */
  async decideHeldSync(sourceId: string, holdId: string, decision: 'approve' | 'reject'): Promise<string | undefined> {
    const { data } = await apiClient.post<{ state?: string }>(
      `${admin(sourceId)}/full-sync/${encodeURIComponent(holdId)}/decision`,
      { decision },
      QUIET,
    );
    return data?.state;
  },

  heldEmails: (sourceId: string, cursor: string | null) =>
    page<HeldEmail>(`${admin(sourceId)}/held-emails`, 'heldEmails', cursor),

  /** `applied`, or `unchanged`: nothing to confirm, or the account changed since `seen` was listed. */
  async confirmHeldEmail(sourceId: string, { email, seen }: HeldEmail): Promise<string | undefined> {
    const { data } = await apiClient.post<{ result?: string }>(`${admin(sourceId)}/held-emails/confirm`, { email, seen }, QUIET);
    return data?.result;
  },

  /** Whether this source waits to be reopened, and why. Only an explicit `true` says so. */
  async reopenState(sourceId: string): Promise<{ needed: boolean; afterRestore: boolean }> {
    const { data } = await apiClient.get<{ reopenNeeded?: unknown; reopenReason?: unknown }>(
      `${admin(sourceId)}/settings`,
      QUIET,
    );
    // A reason this screen does not know gets the general words.
    return { needed: data?.reopenNeeded === true, afterRestore: data?.reopenReason === 'restore' };
  },

};

/** The two addresses the sending program needs. */
export function pushAddresses(sourceId: string): { token: string; push: string } {
  const base = (getApiBaseUrl() || (typeof window === 'undefined' ? '' : window.location.origin)).replace(/\/$/, '');
  return {
    token: `${base}/api/v1/oauth2/token`,
    push: `${base}/api/v1/connectors/${encodeURIComponent(sourceId)}/ingest`,
  };
}
