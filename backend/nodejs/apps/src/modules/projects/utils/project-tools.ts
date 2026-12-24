import {
  AICommandOptions,
  AIServiceCommand,
} from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import {
  BadRequestError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { Logger } from '../../../libs/services/logger.service';
import { bareToolFullName } from '../../enterprise_search/utils/project-context';
import { AppConfig } from '../../tokens_manager/config/config';
import { PROJECT_TOOLS_MAX } from '../constants/constants';
import { isSourceHandle } from './saved-source-names';
import { SOURCE_NAMES_TIMEOUT_MS, sourceHandle } from './source-names';

const logger = Logger.getInstance({ service: 'ProjectTools' });

const MCP_PREFIX = 'mcp_';
/** Seconds the listing may spend on servers whose tools are not cached: less than the wait for the listing itself. */
const TOOLS_WITHIN_S = 2;

const isMcpTool = (tool: string): boolean =>
  bareToolFullName(tool).startsWith(MCP_PREFIX);

/** The MCP tools the caller has. */
interface CallerMcpTools {
  /**
   * Each with its server's id in front, and as chat names it when the server is the organization's. A personal server's
   * name and tools are its owner's to choose, so a plain name that matches one says nothing about whose it is.
   */
  names: ReadonlySet<string>;
  /** A tool of the caller's personal servers by its plain name: what it is stored as. */
  personal: ReadonlyMap<string, string>;
  /** Why a tool may be missing: the listing failed, or it holds only the servers that answered (or none is allowed). */
  gap?: 'failed' | 'partial';
}

const NO_TOOLS = {
  names: new Set<string>(),
  personal: new Map<string, string>(),
};

// One lookup per request: a save asks for what to keep, then for what to show.
const toolsByRequest = new WeakMap<
  AuthenticatedUserRequest,
  Promise<CallerMcpTools>
>();

function callerMcpTools(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
): Promise<CallerMcpTools> {
  const known = toolsByRequest.get(req);
  if (known) return known;
  const asked = fetchMcpTools(appConfig, req);
  toolsByRequest.set(req, asked);
  return asked;
}

async function fetchMcpTools(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
): Promise<CallerMcpTools> {
  try {
    const options: AICommandOptions = {
      uri: `${appConfig.connectorBackend}/api/v1/mcp-servers/my-mcp-servers?includeTools=true&toolsWithin=${String(TOOLS_WITHIN_S)}`,
      method: HttpMethod.GET,
      headers: {
        ...(req.headers as Record<string, string>),
        'Content-Type': 'application/json',
      },
      timeoutMs: SOURCE_NAMES_TIMEOUT_MS,
    };
    const response = await new AIServiceCommand<{
      instances?: Array<{
        _id: string;
        scope?: string;
        tools?: Array<{ namespacedName: string }>;
        toolsErrorCode?: string | null;
      }>;
    }>(options).execute();
    if (response.statusCode !== HTTP_STATUS.OK) {
      logger.warn('MCP server lookup for a project did not succeed', {
        status: response.statusCode,
      });
      // Refused: MCP servers are switched off, or the token may not read them. Asking again gives the same.
      const refused = response.statusCode === HTTP_STATUS.FORBIDDEN;
      return { ...NO_TOOLS, gap: refused ? 'partial' : 'failed' };
    }
    const instances = response.data?.instances ?? [];
    const names = new Set<string>();
    const personal = new Map<string, string>();
    for (const { _id, scope, tools } of instances) {
      for (const { namespacedName } of tools ?? []) {
        const withServer = `${_id}:${namespacedName}`;
        names.add(withServer);
        if (scope === 'personal') personal.set(namespacedName, withServer);
        else names.add(namespacedName);
      }
    }
    return {
      names,
      personal,
      ...(instances.some(({ toolsErrorCode }) => toolsErrorCode) && {
        gap: 'partial' as const,
      }),
    };
  } catch (error) {
    logger.warn('Failed to list MCP servers for a project', { error });
    return { ...NO_TOOLS, gap: 'failed' };
  }
}

/** By the whole name: the start of one does not tell a server `git` from a server `git hub`. */
const isShown = (tool: string, names: ReadonlySet<string>): boolean =>
  !isMcpTool(tool) || names.has(tool);

/**
 * The projects with only the tools the caller can see: an MCP tool's name says which server it comes from. One that is
 * not among the caller's own is sent as a stand-in, as a source they can't open is, so a list sent back keeps it.
 */
export async function withVisibleTools<
  P extends { _id: unknown; tools?: string[] },
>(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  projects: P[],
): Promise<P[]> {
  if (!projects.some((project) => project.tools?.some(isMcpTool))) {
    return projects;
  }
  const { names } = await callerMcpTools(appConfig, req);
  return projects.map((project) => {
    const tools = project.tools ?? [];
    const hidden = tools
      .filter((tool) => !isShown(tool, names))
      .map((tool) => sourceHandle(appConfig, project._id, tool))
      .sort();
    if (hidden.length === 0) return project;
    return {
      ...project,
      tools: [...tools.filter((tool) => isShown(tool, names)), ...hidden],
    };
  });
}

/**
 * The tools to store for a save: the list sent replaces what the caller can see. A stored tool they can't see stays,
 * and so does one whose stand-in is sent when they can see it by now. A name that is not one of theirs is not added,
 * whether the project holds it or not, so a guessed name is told nothing about. `removed` names the stand-ins of the
 * tools to remove; without a list sent, everything else stays.
 *
 * Refused while it can't be told which tools are theirs: a tool just ticked would be left out without a word.
 */
export async function toolsToSave(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  project: { _id: unknown; tools: string[] },
  sent: string[] | undefined,
  removed: string[] = [],
): Promise<string[]> {
  const gone = new Set(removed);
  const handleOf = (tool: string): string =>
    sourceHandle(appConfig, project._id, tool);
  const stored = project.tools.filter((tool) => !gone.has(handleOf(tool)));
  if (!sent) return stored;
  const given = sent.filter((tool) => !isSourceHandle(tool));
  const standIns = new Set(sent.filter(isSourceHandle));
  const sentBack = stored.filter((tool) => standIns.has(handleOf(tool)));
  // Whose the MCP tools are only matters for one that is named, or left out of the list without its stand-in.
  const leftOut = stored.filter((tool) => !standIns.has(handleOf(tool)));
  if (![...given, ...leftOut].some(isMcpTool)) {
    return withinLimit([...given, ...sentBack]);
  }
  const { names, personal, gap } = await callerMcpTools(appConfig, req);
  // A shared tool can have the same full name as a personal one: the plain name is then the shared one's.
  const named = given.map((tool) =>
    names.has(tool) ? tool : (personal.get(tool) ?? tool),
  );
  if (
    gap === 'failed' ||
    (gap && named.some((tool) => !isShown(tool, names)))
  ) {
    throw new ServiceUnavailableError(
      "Tools can't be checked right now. Try again in a moment.",
    );
  }
  return withinLimit([
    ...named.filter((tool) => isShown(tool, names)),
    ...stored.filter(
      (tool) => !isShown(tool, names) || standIns.has(handleOf(tool)),
    ),
  ]);
}

/** Each tool once. The ones kept are counted too: past the limit, the list a read returns could not be sent back. */
function withinLimit(list: string[]): string[] {
  const tools = new Set(list);
  if (tools.size > PROJECT_TOOLS_MAX) {
    throw new BadRequestError(
      `A project may list at most ${String(PROJECT_TOOLS_MAX)} tools`,
    );
  }
  return [...tools];
}
