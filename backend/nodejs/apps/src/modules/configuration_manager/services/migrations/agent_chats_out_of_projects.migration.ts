import { Logger } from '../../../../libs/services/logger.service';
import {
  AgentSessionInProject,
  ConversationRepository,
  getConversationRepository,
} from '../../../../libs/repositories/conversation';
import { conversationExtensions } from '../../../enterprise_search/services/conversation/conversation-extensions';
import { announceProjectMove } from '../../../enterprise_search/utils/chat-section-change';
import { asOrg } from '../../../../libs/repositories/pg-util';
import { NotificationContainer } from '../../../notification/container/notification.container';

const BATCH_SIZE = 200;

export interface AgentChatsOutOfProjectsResult {
  /** Agent chats found in a project. */
  found: number;
  /** Of those, the ones the project could read (`projectVisibility: 'project'`). */
  projectReadable: number;
  /** Of those, the ones with people named on them (share rows). */
  withMembers: number;
  /** Taken out of their project by this run. */
  moved: number;
  /**
   * Not taken out: the chat changed between the read and the write again after it was read a second time, or it was no
   * longer an agent chat in a project (another server moved or deleted it). With `moved` and `errored`, adds up to `found`.
   */
  skipped: number;
  errored: number;
}

/**
 * Everything in a project uses only the assistant with the project's knowledge, so an agent chat is never in one. Takes
 * every live agent chat that is still in a project out of it, with the same write as an unlink (the project link and
 * the access policy's placement fields cleared, the access version and the chat's revision moved). The chat stays its
 * owner's, in the agent's own list. Runs on every start, so a chat an older server linked during an upgrade is moved
 * out at the next one; a run with nothing left to move writes nothing.
 */
export class AgentChatsOutOfProjectsMigration {
  constructor(
    private readonly logger: Logger,
    private readonly repo: ConversationRepository = getConversationRepository(),
    private readonly batchSize: number = BATCH_SIZE,
  ) {}

  async run(): Promise<AgentChatsOutOfProjectsResult> {
    const result: AgentChatsOutOfProjectsResult = {
      found: 0,
      projectReadable: 0,
      withMembers: 0,
      moved: 0,
      skipped: 0,
      errored: 0,
    };
    const move = mover(this.repo);
    let after: string | null = null;
    for (;;) {
      const page: AgentSessionInProject[] =
        await this.repo.listAgentSessionsInProjects(after, this.batchSize);
      for (const session of page) {
        result.found++;
        if (session.projectVisibility === 'project') result.projectReadable++;
        if (session.hasMembers) result.withMembers++;
        try {
          const outcome = await this.moveOut(move, session);
          if (!('moved' in outcome)) {
            result.skipped++;
            // Left for the next start, which moves it if it is still in a project.
            // Gone from its project already (another server's move or delete) is nothing to act on.
            this.logger[outcome.stillInProject ? 'warn' : 'info'](
              'project.agent_chat_move_out_skipped',
              {
                conversation_id: session.id,
                org_id: session.orgId,
                still_in_project: outcome.stillInProject,
              },
            );
            continue;
          }
          result.moved++;
          const { moved } = outcome;
          await this.announce(moved);
          // Its named people keep what their rows give them, now outside the project: listed for a manual look.
          if (moved.hasMembers) {
            this.logger.info('project.agent_chat_with_members_moved_out', {
              conversation_id: moved.id,
              org_id: moved.orgId,
              project_id: moved.projectId,
            });
          }
        } catch (error) {
          result.errored++;
          this.logger.error('project.agent_chat_move_out_failed', {
            conversation_id: session.id,
            org_id: session.orgId,
            error_type: error instanceof Error ? error.name : typeof error,
          });
        }
      }
      const last = page.at(-1);
      if (last === undefined || page.length < this.batchSize) break;
      after = last.id;
    }

    this.logger.info('project.agent_chats_moved_out', {
      found: result.found,
      project_readable: result.projectReadable,
      with_members: result.withMembers,
      moved: result.moved,
      skipped: result.skipped,
      errored: result.errored,
    });
    return result;
  }

  /**
   * After the move is saved, as an unlink does: its owner and named people who can still read it are told it left the
   * project's sidebar (`announceProjectMove`). Its named people are read only when it has any. A failed read or check
   * tells nobody; the chat stays moved and their lists show it on their next read. Boot runs this after the server
   * starts (`index.ts`: `start`, then `runMigration`), so tabs that reconnected by then are told.
   */
  private async announce(moved: AgentSessionInProject): Promise<void> {
    // No socket service, no open tab to tell: the reads would be wasted.
    if (NotificationContainer.getNotificationService() === null) return;
    try {
      await asOrg(moved.orgId, async () => {
        const now = moved.hasMembers
          ? await this.repo.findById(moved.id)
          : null;
        await announceProjectMove({
          chat: {
            orgId: moved.orgId,
            conversationId: moved.id,
            ...(moved.agentKey !== undefined && { agentKey: moved.agentKey }),
          },
          ownerId: moved.userId,
          before: { projectId: moved.projectId },
          after: { projectId: null, sharedWith: now?.sharedWith ?? [] },
        });
      });
    } catch (error) {
      this.logger.warn('project.agent_chat_move_out_announce_failed', {
        conversation_id: moved.id,
        org_id: moved.orgId,
        error_type: error instanceof Error ? error.name : typeof error,
      });
    }
  }

  /**
   * Moves the chat out, or says why not. A write that misses (the chat changed after the page was read: its project, or
   * its revision) reads the chat again and tries once more while it is still an agent chat in a project.
   */
  private async moveOut(
    move: (session: AgentSessionInProject) => Promise<boolean>,
    session: AgentSessionInProject,
  ): Promise<{ moved: AgentSessionInProject } | { stillInProject: boolean }> {
    if (await move(session)) return { moved: session };
    const again = await this.repo.findAgentSessionInProject(
      session.orgId,
      session.id,
    );
    if (again === null) return { stillInProject: false };
    return (await move(again)) ? { moved: again } : { stillInProject: true };
  }
}

/**
 * How a chat is moved out: the access policy's own move when it has one (its access version and placement fields are
 * written as its store keeps them), else the repository's move with the policy's changes as document-store updates.
 */
function mover(
  repo: ConversationRepository,
): (session: AgentSessionInProject) => Promise<boolean> {
  const acl = conversationExtensions().acl;
  if (acl.moveAgentChatOutOfProject !== undefined)
    return (session) =>
      acl.moveAgentChatOutOfProject?.(session) ?? Promise.resolve(false);
  return (session) =>
    repo.moveAgentSessionOutOfProject(session, unlinkEdition(session));
}

/**
 * What unlinking the chat also writes for the access policy, as `setConversationProject` does with `projectId: null`:
 * the policy's placement fields for "in no project" and its access-version bump.
 */
function unlinkEdition(
  session: AgentSessionInProject,
): Record<string, unknown> {
  const acl = conversationExtensions().acl;
  const { unset } = acl.projectPlacement(
    {
      projectId: session.projectId,
      ...(session.projectVisibility !== undefined && {
        visibility: session.projectVisibility,
      }),
    },
    {},
    new Date(),
  );
  return {
    ...(unset.length > 0 && {
      $unset: Object.fromEntries(unset.map((field) => [field, ''] as const)),
    }),
    ...acl.versionBump(),
  };
}
