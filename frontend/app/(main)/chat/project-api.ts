import { apiClient } from '@/lib/api';
import type { ProcessedError } from '@/lib/api/api-error';
import { useChatStore } from './store';
import { revalidateSwrKey, SWR_NS, writeSwrKey } from '@/lib/api/swr-cache';
import { noteDetailWrite } from './project-detail-writes';
import type {
  CreateProjectInput,
  ListProjectsParams,
  ProjectDetail,
  ProjectMember,
  ProjectMemberRole,
  ProjectPrincipalType,
  ProjectsListResult,
  UpdateProjectInput,
} from './project-types';
import { recordStep } from '@/app/(main)/components/getting-started/store';

const PROJECTS_BASE_URL = '/api/v1/projects';

/** When the read that returned a project answer started: the server checked its sources' access no earlier. */
const readStartedAt = new WeakMap<ProjectDetail, number>();
export const checkedSince = (project: ProjectDetail): number | undefined => readStartedAt.get(project);

/** SWR key of one project's detail (`GET /projects/:projectId`). */
export const projectDetailKey = (projectId: string) => [SWR_NS.projectDetails, projectId] as const;

/**
 * Marks a deleted or left project as gone (`null`) without asking the server:
 * that would only bring back a 404. Readers treat `null` like that 404.
 */
function forgetProject(projectId: string): void {
  noteDetailWrite(projectId);
  writeSwrKey<ProjectDetail | null>(projectDetailKey(projectId), null);
}

/** Pin, unpin, archive or unarchive; readers of the cached project then refetch it. */
async function postProjectAction(
  projectId: string,
  action: 'archive' | 'unarchive' | 'pin' | 'unpin',
): Promise<ProjectDetail> {
  const { data } = await apiClient.post<{ project: ProjectDetail }>(
    `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}/${action}`,
  );
  revalidateSwrKey(projectDetailKey(projectId));
  return data.project;
}

/** One row from `GET /:projectId/conversations` — raw `chatSessions` fields (not the enriched `/conversations` shape). */
export interface ProjectConversationRow {
  _id: string;
  title?: string;
  sessionType: 'chat' | 'agent';
  agentKey?: string;
  userId: string;
  initiator: string;
  isShared: boolean;
  isArchived: boolean;
  status: string;
  lastActivityAt: number;
  projectVisibility?: 'private' | 'project';
  createdAt: string;
  updatedAt: string;
}

/**
 * One section of the project's chat list. `shared`: every chat someone besides the caller can read, too: someone else's,
 * and their own with people added or readable by the project. `own`: their own that nobody else can read.
 */
export type ProjectConversationSection = 'shared' | 'own';

export interface ProjectConversationsResult {
  conversations: ProjectConversationRow[];
  pagination: {
    page: number;
    limit: number;
    totalCount: number;
    totalPages: number;
  };
}

/** `suppressErrorToast` as the API client takes it: always, or for the failures the caller shows itself. */
type QuietWhen = boolean | ((error: ProcessedError) => boolean);

export const ProjectApi = {
  async list(params: ListProjectsParams = {}, options: { suppressErrorToast?: boolean } = {}): Promise<ProjectsListResult> {
    const { data } = await apiClient.get<ProjectsListResult>(PROJECTS_BASE_URL, {
      ...(options.suppressErrorToast ? { suppressErrorToast: true } : {}),
      params: {
        page: params.page ?? 1,
        limit: params.limit ?? 20,
        ...(params.search ? { search: params.search } : {}),
        scope: params.scope ?? 'mine',
        ...(params.includeArchived !== undefined
          ? { includeArchived: params.includeArchived }
          : {}),
        ...(params.isArchived !== undefined
          ? { isArchived: params.isArchived }
          : {}),
      },
    });
    return data;
  },

  async get(projectId: string, options: { suppressErrorToast?: QuietWhen } = {}): Promise<ProjectDetail> {
    const url = `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}`;
    const startedAt = Date.now();
    const { data } = options.suppressErrorToast
      ? await apiClient.get<{ project: ProjectDetail }>(url, { suppressErrorToast: options.suppressErrorToast })
      : await apiClient.get<{ project: ProjectDetail }>(url);
    if (data.project) readStartedAt.set(data.project, startedAt);
    return data.project;
  },

  async create(input: CreateProjectInput): Promise<ProjectDetail> {
    const { data } = await apiClient.post<{ project: ProjectDetail }>(
      PROJECTS_BASE_URL,
      input,
    );
    recordStep('createProject');
    if (input.instructions?.trim()) recordStep(`projectInstructions:${data.project._id}`);
    return data.project;
  },

  async update(projectId: string, patch: UpdateProjectInput): Promise<ProjectDetail> {
    const { data } = await apiClient.patch<{ project: ProjectDetail }>(
      `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}`,
      patch,
    );
    if (patch.instructions?.trim()) recordStep(`projectInstructions:${projectId}`);
    return data.project;
  },

  async remove(projectId: string): Promise<void> {
    await apiClient.delete(`${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}`);
    // The server unlinks the project's chats, so they move into Recents (the rail's own load and the cached lists).
    useChatStore.getState().bumpConversationsVersion();
    forgetProject(projectId);
  },

  archive: (projectId: string) => postProjectAction(projectId, 'archive'),
  unarchive: (projectId: string) => postProjectAction(projectId, 'unarchive'),
  pin: (projectId: string) => postProjectAction(projectId, 'pin'),
  unpin: (projectId: string) => postProjectAction(projectId, 'unpin'),

  async listConversations(
    projectId: string,
    params: { page?: number; limit?: number; section?: ProjectConversationSection } = {},
    options: { suppressErrorToast?: QuietWhen } = {},
  ): Promise<ProjectConversationsResult> {
    const { data } = await apiClient.get<ProjectConversationsResult>(
      `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}/conversations`,
      {
        params: {
          page: params.page ?? 1,
          limit: params.limit ?? 20,
          ...(params.section && { section: params.section }),
        },
        ...(options.suppressErrorToast ? { suppressErrorToast: options.suppressErrorToast } : {}),
      },
    );
    return data;
  },

  /** Lazily creates (idempotent) the project's hidden linked Collection and returns its id — call before the first upload. */
  async ensureKnowledgeBase(projectId: string): Promise<string> {
    const { data } = await apiClient.post<{ kbId: string }>(
      `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}/knowledge-base`,
    );
    return data.kbId;
  },

  async listMembers(
    projectId: string,
    /** `quiet`: the caller shows the failure itself, so the API client adds no toast. */
    { quiet = false }: { quiet?: boolean } = {},
  ): Promise<ProjectMember[]> {
    const url = `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}/members`;
    const { data } = quiet
      ? await apiClient.get<{ members: ProjectMember[] }>(url, { suppressErrorToast: true })
      : await apiClient.get<{ members: ProjectMember[] }>(url);
    return data.members ?? [];
  },

  async upsertMembers(
    projectId: string,
    members: Array<{
      principalId: string;
      principalType?: ProjectPrincipalType;
      role: ProjectMemberRole;
    }>,
    /** `quiet`: the caller shows the failure itself, so the API client adds no toast. */
    { quiet = false }: { quiet?: boolean } = {},
  ): Promise<ProjectMember[]> {
    const url = `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}/members`;
    const { data } = quiet
      ? await apiClient.put<{ members: ProjectMember[] }>(url, { members }, { suppressErrorToast: true })
      : await apiClient.put<{ members: ProjectMember[] }>(url, { members });
    return data.members ?? [];
  },

  /**
   * Removes a member, or — with the caller's own user id — leaves the
   * project. `removed` is false when the principal was no longer a member.
   */
  async removeMember(
    projectId: string,
    memberPrincipalId: string,
    principalType: ProjectPrincipalType = 'user',
    /** `quiet`: the caller shows the failure itself, so the API client adds no toast. */
    { quiet = false }: { quiet?: boolean } = {},
  ): Promise<{ members: ProjectMember[]; removed: boolean }> {
    const { data } = await apiClient.delete<{ members?: ProjectMember[]; removed?: boolean }>(
      `${PROJECTS_BASE_URL}/${encodeURIComponent(projectId)}/members/${encodeURIComponent(memberPrincipalId)}`,
      { params: { principalType }, ...(quiet ? { suppressErrorToast: true } : {}) },
    );
    // Older servers omit `removed`; a 200 from them always meant a removal.
    return { members: data.members ?? [], removed: data.removed !== false };
  },

  /** Removes the caller (`myUserId`) from the project; once left, it is no longer theirs to open. */
  async leave(projectId: string, myUserId: string): Promise<{ members: ProjectMember[]; removed: boolean }> {
    const result = await ProjectApi.removeMember(projectId, myUserId);
    if (result.removed) forgetProject(projectId);
    return result;
  },

  async setConversationProject(
    conversationId: string,
    projectId: string | null,
    opts: { agentKey?: string } = {},
  ): Promise<void> {
    const base = opts.agentKey
      ? `/api/v1/agents/${encodeURIComponent(opts.agentKey)}/conversations`
      : '/api/v1/conversations';
    await apiClient.put(`${base}/${encodeURIComponent(conversationId)}/project`, {
      projectId,
    });
  },

  async setConversationProjectVisibility(
    conversationId: string,
    visibility: 'private' | 'project',
    /** `quiet`: the caller shows the failure itself, so the API client adds no toast. */
    opts: { agentKey?: string; quiet?: boolean } = {},
  ): Promise<void> {
    const base = opts.agentKey
      ? `/api/v1/agents/${encodeURIComponent(opts.agentKey)}/conversations`
      : '/api/v1/conversations';
    const url = `${base}/${encodeURIComponent(conversationId)}/project-visibility`;
    if (opts.quiet) await apiClient.patch(url, { visibility }, { suppressErrorToast: true });
    else await apiClient.patch(url, { visibility });
  },
};
