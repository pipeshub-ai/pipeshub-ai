import useSWR from 'swr';
import { apiClient } from '@/lib/api';
import { isProcessedError } from '@/lib/api/api-error';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';

export type SetupStepId = 'model' | 'embeddings' | 'storage' | 'app' | 'mail' | 'invite';

export interface SetupStepSpec {
  id: SetupStepId;
  /** The panel that sets it up. */
  panel?: 'llm' | 'embedding' | 'storage' | 'smtp' | 'invite';
  /** A step with no panel goes to its page. */
  route?: string;
  /** A step that cannot be finished before another one. */
  after?: SetupStepId;
}

export const SETUP_STEPS: readonly SetupStepSpec[] = [
  { id: 'model', panel: 'llm' },
  { id: 'embeddings', panel: 'embedding' },
  // Once chosen, storage is not changed: a done step opens nothing.
  { id: 'storage', panel: 'storage' },
  { id: 'app', route: '/workspace/connectors/team' },
  { id: 'mail', panel: 'smtp' },
  { id: 'invite', panel: 'invite', after: 'mail' },
];

/** `locked`: steps this admin cannot do themselves. */
export type SetupDone = Record<SetupStepId, boolean> & { locked?: SetupStepId[] };

const QUIET = { suppressErrorToast: true } as const;
const CM = '/api/v1/configurationManager';

const nonEmpty = (v: unknown): boolean => Array.isArray(v) && v.length > 0;

// OSS answers 400 while no storage settings are saved; that is "not chosen yet", not an outage.
async function readStorageType(): Promise<string | undefined> {
  try {
    const { data } = await apiClient.get<{ storageType?: string; confirmPending?: boolean; configured?: boolean }>(
      `${CM}/storageConfig`,
      QUIET,
    );
    if (data?.confirmPending) return undefined;
    // `configured` without a type: storage is set up, and this admin is not shown its settings.
    return data?.storageType ?? (data?.configured ? 'configured' : undefined);
  } catch (error) {
    if (isProcessedError(error) && error.statusCode === 400) return undefined;
    throw error;
  }
}

/** What is set up, read from the server each time: the list never trusts a flag of its own. */
export async function readSetupDone(): Promise<SetupDone> {
  const [models, storageType, smtp, apps, users] = await Promise.all([
    apiClient
      .get<{
        models?: { llm?: unknown; embedding?: unknown };
        /** Model types set by someone else: the caller's own list says nothing about them. */
        lockedModels?: { embedding?: { configured: boolean }; llm?: unknown };
      }>(`${CM}/ai-models`, QUIET)
      .then((r) => r.data),
    readStorageType(),
    apiClient.get<{ configured?: boolean; locked?: boolean }>(`${CM}/smtpConfig/status`, QUIET).then((r) => r.data),
    apiClient
      .get<{ connectors?: unknown[] }>('/api/v1/connectors', { ...QUIET, params: { scope: 'team', page: 1, limit: 1 } })
      .then((r) => r.data),
    apiClient
      .get<{ users?: unknown[]; pagination?: { totalCount?: number } }>('/api/v1/users', { ...QUIET, params: { page: 1, limit: 2 } })
      .then((r) => r.data),
  ]);
  const lockedEmbedding = models?.lockedModels?.embedding;
  const locked: SetupStepId[] = [];
  if (models?.lockedModels?.llm) locked.push('model');
  if (lockedEmbedding) locked.push('embeddings');
  if (smtp?.locked) locked.push('mail');
  return {
    ...(locked.length && { locked }),
    model: nonEmpty(models?.models?.llm),
    embeddings: lockedEmbedding ? lockedEmbedding.configured : nonEmpty(models?.models?.embedding),
    storage: Boolean(storageType),
    app: nonEmpty(apps?.connectors),
    mail: smtp?.configured === true,
    // The admin is the first user; anyone else means someone was invited.
    invite: (users?.pagination?.totalCount ?? users?.users?.length ?? 0) > 1,
  };
}

// In the team connector namespace, so adding or removing one ticks its step at once.
export const SETUP_STATUS_KEY = [SWR_NS.teamConnectorLists, 'setup-status'] as const;

/** The setup steps with whether each is done, for the list and the setup chat; null steps for anyone but an admin. */
export function useSetupProgress(isAdmin: boolean) {
  const { data, isLoading, error, mutate } = useSWR(isAdmin ? SETUP_STATUS_KEY : null, readSetupDone, SWR_POLICY.list30s);
  return {
    steps: data
      ? SETUP_STEPS.map((spec) => ({ ...spec, done: data[spec.id], locked: data.locked?.includes(spec.id) ?? false }))
      : null,
    isLoading,
    failed: Boolean(error),
    refresh: () => mutate(),
  };
}
