/**
 * Prompt library repository: prompts people save, and the ones published to their organisation.
 *
 * Who may see or change a prompt is part of every query, never a check made before it: a prompt unpublished between a check
 * and a write would otherwise be edited by someone who can no longer see it.
 */

export type PromptVisibility = 'private' | 'org';

export interface PromptDto {
  _id: string;
  orgId: string;
  createdBy: string;
  title: string;
  content: string;
  visibility: PromptVisibility;
  createdAt: Date;
  updatedAt: Date;
}

export interface NewPrompt {
  orgId: string;
  createdBy: string;
  title: string;
  content: string;
}

export interface PromptPatch {
  title?: string;
  content?: string;
}

/**
 * Who is writing. A private prompt may be changed by its creator only; a published one by an organisation admin only
 * (its creator included, who must still be one).
 */
export interface PromptWriter {
  userId: string;
  isAdmin: boolean;
}

export interface PromptListQuery {
  /** `mine`: every prompt the viewer created, published or not. `org`: every published prompt of the organisation. */
  scope: 'mine' | 'org';
  /** Matched against title and content, ignoring case, as plain text. */
  search?: string;
  skip: number;
  limit: number;
}

export interface PromptRepository {
  /** Always creates a private prompt. */
  create(input: NewPrompt): Promise<PromptDto>;

  /** One page, last changed first, and the count of all matches. */
  list(
    orgId: string,
    viewerId: string,
    query: PromptListQuery,
  ): Promise<{ rows: PromptDto[]; total: number }>;

  /** The prompt if the viewer can see it (their own, or published), else null. */
  findVisible(
    orgId: string,
    viewerId: string,
    id: string,
  ): Promise<PromptDto | null>;

  /** Null when there is no such prompt that this writer may change. */
  update(
    orgId: string,
    id: string,
    writer: PromptWriter,
    patch: PromptPatch,
  ): Promise<PromptDto | null>;

  /** False when there is no such prompt that this writer may change. */
  delete(orgId: string, id: string, writer: PromptWriter): Promise<boolean>;

  /** Publishes a prompt of `creatorId`; null when they have no such prompt. The caller checks that they are an admin. */
  publish(
    orgId: string,
    creatorId: string,
    id: string,
  ): Promise<PromptDto | null>;

  /** Makes a published prompt private again; null when it is not published. The caller checks the admin. */
  unpublish(orgId: string, id: string): Promise<PromptDto | null>;
}
