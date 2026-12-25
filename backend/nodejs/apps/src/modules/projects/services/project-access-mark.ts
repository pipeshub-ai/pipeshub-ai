import { randomUUID } from 'crypto';
import { setTimeout as delay } from 'timers/promises';
import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import type { KnowledgeLimitClaim } from '../../../libs/context/request-context';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { markClientSafe } from '../../../libs/errors/reader-friendly';
import { getProjectRepository } from '../../../libs/repositories/project';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { Logger } from '../../../libs/services/logger.service';
import type { AppConfig } from '../../tokens_manager/config/config';
import type { ProjectDto } from '../types/project.interfaces';

const logger = Logger.getInstance({ service: 'ProjectFileAccess' });

/**
 * The stored note that a project's file collection may give more access than the project (`ProjectRepository.accessMark`).
 * `<time>:<id>` is written before every grant, so it outlives this process, whichever server sent the grant. The
 * `projectFileAccess` task checks marked projects until a check that began `LONGEST_GRANT_MS` after the last grant went
 * well. While a check runs the note reads `checking:<time>:<the note before>`: a grant waits for its end, as the check
 * would otherwise take away what a save it has not read just gave.
 */
const CHECKING = 'checking:';

/**
 * No grant is written later than this after it was sent. The connectors service ends one 25 s after it came in, but a
 * statement its database already has can run on: a Neo4j transaction for 120 s, an ArangoDB request for 300 s.
 */
export const LONGEST_GRANT_MS = 10 * 60_000;

/** How long a check may answer, and after which time another one takes over from it. */
const CHECK_TIMEOUT_MS = 30_000;
const CHECK_HOLDS_MS = 60_000;
/** How long a save waits for a running check, which takes one request. */
const WAIT_MS = 10_000;
const POLL_MS = 200;
/** A project marked this recently is left alone: the save that marked it is probably still at work, and closes it itself. */
const STILL_SAVED_MS = 60_000;

const LIMIT_PATH = '/api/v1/entity/internal/project-access/limit';

const timeOf = (mark: string): number => Number(mark.split(':')[0]) || 0;

/** The note a check found, from the check's own. */
const noteIn = (checking: string): string =>
  checking.slice(checking.indexOf(':', CHECKING.length) + 1);

const isChecked = (mark: string | null): boolean =>
  mark?.startsWith(CHECKING) === true &&
  Date.now() - timeOf(mark.slice(CHECKING.length)) < CHECK_HOLDS_MS;

/** The mark once no check runs; undefined when there is no live project. */
export async function whenNotChecked(
  projectId: string,
): Promise<string | null | undefined> {
  const until = Date.now() + WAIT_MS;
  for (;;) {
    const mark = await getProjectRepository().accessMark(projectId);
    if (mark === undefined || !isChecked(mark)) return mark;
    if (Date.now() >= until) {
      throw markClientSafe(
        new ServiceUnavailableError(
          "The project's files are being checked. Try again in a minute.",
        ),
      );
    }
    await delay(POLL_MS);
  }
}

/** Notes that access is about to be given, or may be more than the project gives. Throws when that can't be stored. */
export async function markAccess(projectId: string): Promise<void> {
  // Another grant may mark it between the read and the write.
  for (let attempt = 1; attempt <= 20; attempt++) {
    const mark = await whenNotChecked(projectId);
    if (mark === undefined) break;
    const next = `${String(Date.now())}:${randomUUID()}`;
    if (await getProjectRepository().moveAccessMark(projectId, mark, next))
      return;
  }
  throw markClientSafe(
    new ServiceUnavailableError(
      "Access to the project's files could not be changed. Try again.",
    ),
  );
}

/** The most the project gives on its files, as the connectors service names roles. */
function givenBy(project: ProjectDto): Pick<LimitBody, 'users' | 'teamIds'> {
  const users: LimitBody['users'] = {};
  const teamIds: string[] = [];
  for (const m of project.members) {
    if (m.principalType === 'team') teamIds.push(m.principalId);
    else users[m.principalId] = m.role === 'editor' ? 'WRITER' : 'READER';
  }
  users[project.userId] = 'OWNER';
  if (project.visibility === 'org') teamIds.push(`all_${project.orgId}`);
  return { users, teamIds };
}

interface LimitBody {
  collectionId: string;
  users: Record<string, 'OWNER' | 'WRITER' | 'READER'>;
  teamIds: string[];
}

type Limited =
  | { found: false }
  | {
      found: true;
      closed: number;
      lowered: number;
      ownersLeft: number;
      /** Whether the project's owner holds the role; an older connectors service doesn't say. */
      owned?: boolean;
    };

type TokenConfig = Pick<AppConfig, 'jwtSecret' | 'scopedJwtSecret'>;

const serviceToken = (
  config: TokenConfig,
  claims: {
    orgId: string;
    userId?: string;
    knowledgeLimit?: KnowledgeLimitClaim | null;
    scopes: string[];
  },
): string =>
  `Bearer ${new AuthTokenService(
    config.jwtSecret,
    config.scopedJwtSecret,
  ).generateScopedToken(claims, '5m')}`;

/**
 * What the connectors service takes a project's grant with: only after `markAccess`. Without a caller, the owner's grant
 * only. The caller's limit is null for none: a token for a caller that doesn't say is refused.
 */
export const grantToken = (
  config: TokenConfig,
  orgId: string,
  caller?: { userId: string; knowledgeLimit: KnowledgeLimitClaim | null },
): string =>
  serviceToken(config, {
    orgId,
    ...caller,
    scopes: [TokenScopes.PROJECT_FILES_GRANT],
  });

/** Gives the project's stored owner, and nobody else, the owner's grant. False when it is refused, as for one who is gone or deactivated. */
async function giveOwner(
  config: Pick<AppConfig, 'connectorBackend'> & TokenConfig,
  project: ProjectDto,
  collectionId: string,
): Promise<boolean> {
  const { statusCode } = await new AIServiceCommand({
    uri: `${config.connectorBackend}/api/v1/kb/${encodeURIComponent(collectionId)}/permissions`,
    method: HttpMethod.POST,
    headers: {
      Authorization: grantToken(config, project.orgId),
      'Content-Type': 'application/json',
    },
    body: {
      userIds: [project.userId],
      teamIds: [],
      role: 'OWNER',
      byProject: true,
    },
    timeoutMs: CHECK_TIMEOUT_MS,
  }).execute();
  if (statusCode >= 500) {
    throw new Error(
      `Giving a project's owner its files answered ${String(statusCode)}`,
    );
  }
  if (statusCode < 400) return true;
  logger.warn('The owner of a project could not be given its files', {
    projectId: project._id,
    statusCode,
  });
  return false;
}

/**
 * Takes away what the project's files give and the project doesn't, on a service token for its organization: nobody has
 * to be signed in, nor the owner active. The route can't give access. A stored owner without the owner's grant is given it,
 * and another owner's goes at the next check. Returns how many grants it took or lowered; throws when that failed, and the
 * project stays marked.
 */
export async function checkFileAccess(
  config: Pick<AppConfig, 'connectorBackend' | 'jwtSecret' | 'scopedJwtSecret'>,
  orgId: string,
  projectId: string,
  mark: string | null,
): Promise<number> {
  const projects = getProjectRepository();
  const began = Date.now();
  if (isChecked(mark) || (mark && began - timeOf(mark) < STILL_SAVED_MS))
    return 0;
  // What an earlier check that never ended had found; '0:' for a project never checked.
  const before = mark?.startsWith(CHECKING) ? noteIn(mark) : (mark ?? '0:');
  const checking = `${CHECKING}${String(began)}:${before}`;
  // A grant marked it since it was listed: the next run takes it.
  if (!(await projects.moveAccessMark(projectId, mark, checking))) return 0;
  // Read only now: a save stored later gives its access once this check has ended.
  const project = await projects.getLive(projectId);
  const collectionId = project?.linkedKnowledgeBaseId;
  if (!project || project.orgId !== orgId || !collectionId) return 0;
  const body: LimitBody = { collectionId, ...givenBy(project) };
  // When this throws the note stays: the request may still be at work, so grants wait until it no longer counts.
  const response = await new AIServiceCommand<Limited>({
    uri: `${config.connectorBackend}${LIMIT_PATH}`,
    method: HttpMethod.POST,
    headers: {
      Authorization: serviceToken(config, {
        orgId,
        scopes: [TokenScopes.PRINCIPAL_ERASE],
      }),
      'Content-Type': 'application/json',
    },
    body,
    timeoutMs: CHECK_TIMEOUT_MS,
  }).execute();
  const limited = response.data;
  if (response.statusCode !== 200 || !limited) {
    throw new Error(
      `Limiting project file access answered ${String(response.statusCode)}`,
    );
  }
  const taken = limited.found ? limited.closed + limited.lowered : 0;
  let note = checking;
  let given = false;
  if (limited.found && limited.owned === false) {
    // Noted first, as every grant: should this process end here, it is checked as long as any other.
    const now = String(Date.now());
    note = `${CHECKING}${now}:${now}:${randomUUID()}`;
    if (!(await projects.moveAccessMark(projectId, checking, note)))
      return taken;
    given = await giveOwner(config, project, collectionId);
  }
  const settled =
    began - timeOf(before) > LONGEST_GRANT_MS &&
    (!limited.found || (limited.ownersLeft === 0 && limited.owned !== false));
  const next = given ? noteIn(note) : settled ? '' : before;
  await projects.moveAccessMark(projectId, note, next);
  return taken;
}
