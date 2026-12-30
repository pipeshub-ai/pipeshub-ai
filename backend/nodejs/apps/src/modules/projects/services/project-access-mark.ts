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
 * would otherwise take away what a save it has not read just gave. `wait:<until>:<checks>:<the note before>` puts off the
 * next check of files whose owner could not be given them; the next grant's note, or the owner's return, ends the wait.
 */
const CHECKING = 'checking:';
const WAIT = /^wait:\d+:(\d+):(.*)$/;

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

/**
 * The first wait for an owner who could not be given the files. Each further one is twice as long, up to a day, but not
 * while somebody the project doesn't name as its owner still holds the role.
 */
const FIRST_WAIT_MS = 2 * 60_000;
const LONGEST_WAIT_MS = 24 * 60 * 60_000;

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
function givenBy(project: ProjectDto): Pick<LimitBody, 'users' | 'teams'> {
  const users: LimitBody['users'] = {};
  const teams: LimitBody['teams'] = {};
  for (const m of project.members) {
    (m.principalType === 'team' ? teams : users)[m.principalId] =
      m.role === 'editor' ? 'WRITER' : 'READER';
  }
  users[project.userId] = 'OWNER';
  if (project.visibility === 'org') teams[`all_${project.orgId}`] = 'READER';
  return { users, teams };
}

interface LimitBody {
  collectionId: string;
  users: Record<string, 'OWNER' | 'WRITER' | 'READER'>;
  teams: Record<string, 'WRITER' | 'READER'>;
  /** The owner can't be given the files, as they are gone: no other owner is kept for them. */
  ownerGone?: true;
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

/**
 * Gives the project's stored owner, and nobody else, the owner's grant. 'gone' only when the connectors service says that
 * the person is gone or deactivated: any other refusal says nothing about them.
 */
async function giveOwner(
  config: Pick<AppConfig, 'connectorBackend'> & TokenConfig,
  project: ProjectDto,
  collectionId: string,
): Promise<'given' | 'gone' | 'refused'> {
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
  if (statusCode < 400) return 'given';
  logger.warn('The owner of a project could not be given its files', {
    projectId: project._id,
    statusCode,
  });
  return statusCode === 410 ? 'gone' : 'refused';
}

async function limitAccess(
  config: Pick<AppConfig, 'connectorBackend'> & TokenConfig,
  orgId: string,
  body: LimitBody,
): Promise<Limited> {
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
  if (response.statusCode !== 200 || !response.data) {
    throw new Error(
      `Limiting project file access answered ${String(response.statusCode)}`,
    );
  }
  return response.data;
}

/** The person is back: their projects that wait for them are checked at the next run. Doesn't throw: each wait ends by itself. */
export async function checkOwnedSoon(
  orgId: string,
  ownerId: string,
): Promise<void> {
  const projects = getProjectRepository();
  try {
    const limit = 100;
    for (let skip = 0, total = 1; skip < total; skip += limit) {
      const page = await projects.list(orgId, ownerId, {
        scope: 'mine',
        includeArchived: true,
        teamIds: [],
        skip,
        limit,
      });
      total = page.total;
      for (const { _id: id, linkedKnowledgeBaseId } of page.rows) {
        // A check still at work may be about to store a wait.
        const mark = linkedKnowledgeBaseId && (await whenNotChecked(id));
        const before = mark && WAIT.exec(mark)?.[2];
        if (before) await projects.moveAccessMark(id, mark, before);
      }
    }
  } catch (error) {
    logger.warn('The projects of a person who is back are checked later', {
      orgId,
      error: error instanceof Error ? error.message : String(error),
    });
  }
}

/**
 * Takes away what the project's files give and the project doesn't, on a service token for its organization: nobody has
 * to be signed in, nor the owner active. The route can't give access. A stored owner without the owner's grant is given it,
 * and another owner's goes at the next check, or at once when the stored one is gone. Until they have it the project stays
 * marked, checked less and less often. Returns how many grants it took or lowered; throws when that failed, and the project
 * stays marked.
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
  const found = mark?.startsWith(CHECKING) ? noteIn(mark) : (mark ?? '0:');
  const [, checks = '0', before = found] = WAIT.exec(found) ?? [];
  const checking = `${CHECKING}${String(began)}:${found}`;
  // A grant marked it since it was listed: the next run takes it.
  if (!(await projects.moveAccessMark(projectId, mark, checking))) return 0;
  // Read only now: a save stored later gives its access once this check has ended.
  const project = await projects.getLive(projectId);
  const collectionId = project?.linkedKnowledgeBaseId;
  if (!project || project.orgId !== orgId || !collectionId) return 0;
  const body: LimitBody = { collectionId, ...givenBy(project) };
  // When this throws the note stays: the request may still be at work, so grants wait until it no longer counts.
  const limited = await limitAccess(config, orgId, body);
  let taken = limited.found ? limited.closed + limited.lowered : 0;
  let note = checking;
  let given = false;
  let othersLeft = limited.found ? limited.ownersLeft : 0;
  if (limited.found && limited.owned === false) {
    // Noted first, as every grant: should this process end here, it is checked as long as any other.
    const now = String(Date.now());
    note = `${CHECKING}${now}:${now}:${randomUUID()}`;
    if (!(await projects.moveAccessMark(projectId, checking, note)))
      return taken;
    const owner = await giveOwner(config, project, collectionId);
    given = owner === 'given';
    if (owner === 'gone' && limited.ownersLeft > 0) {
      // Held anew, as this is another request that grants wait for.
      const held = `${CHECKING}${String(Date.now())}:${before}`;
      if (!(await projects.moveAccessMark(projectId, note, held))) return taken;
      note = held;
      const rest = await limitAccess(config, orgId, {
        ...body,
        ownerGone: true,
      });
      if (rest.found) taken += rest.closed + rest.lowered;
      othersLeft = rest.found ? rest.ownersLeft : 0;
    }
  }
  let next = before;
  if (given) next = noteIn(note);
  else if (began - timeOf(before) > LONGEST_GRANT_MS) {
    const owned =
      !limited.found || (limited.ownersLeft === 0 && limited.owned !== false);
    const waited = othersLeft > 0 ? 0 : Number(checks);
    const wait = Math.min(FIRST_WAIT_MS * 2 ** waited, LONGEST_WAIT_MS);
    next = owned
      ? ''
      : `wait:${String(Date.now() + wait)}:${String(othersLeft > 0 ? 0 : waited + 1)}:${before}`;
  }
  await projects.moveAccessMark(projectId, note, next);
  return taken;
}
