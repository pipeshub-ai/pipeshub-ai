// Writes which collection holds the files of each project of one organization, with the project's owner and members,
// for `python -m app.scripts.leftover_memberships --projects FILE`. It only reads, and nothing starts it by itself:
//   node dist/scripts/project-collections.js <organization id> <file>
import '../redisProviders';
import { writeFileSync } from 'fs';
import {
  closeAllRedisProviders,
  getPreparedRedisProvider,
} from '../libs/services/redis/connectionProviderFactory';
import { MongoService } from '../libs/services/mongo.service';
import { forEnumeratedOrg } from '../libs/context/orgContext';
import { initDocStore } from '../libs/repositories/doc-store';
import { getOrgRepository } from '../libs/repositories/org';
import { getProjectRepository } from '../libs/repositories/project';
import { usesMongo } from '../libs/repositories/store-select';
import { loadAppConfig } from '../modules/tokens_manager/config/config';

export interface ProjectCollections {
  org: string;
  /** When it was read (ms): the other command changes no collection that was written since. */
  at: number;
  projects: {
    collection: string;
    owner: string;
    /** Only ids and roles. */
    members: { type: 'user' | 'team'; id: string; role: 'viewer' | 'editor' }[];
  }[];
}

export async function projectCollections(
  orgId: string,
): Promise<ProjectCollections> {
  const at = Date.now();
  const linked = await forEnumeratedOrg(
    orgId,
    'project-collections',
    async () => {
      if (!(await getOrgRepository().getLive(orgId)))
        throw new Error(
          'The organization does not exist. No file was written.',
        );
      return getProjectRepository().listWithLinkedKb(orgId);
    },
  );
  return {
    org: orgId,
    at,
    projects: linked.flatMap((p) =>
      p.linkedKnowledgeBaseId
        ? [
            {
              collection: p.linkedKnowledgeBaseId,
              owner: p.userId,
              members: p.members.map((m) => ({
                type: m.principalType,
                id: m.principalId,
                role: m.role,
              })),
            },
          ]
        : [],
    ),
  };
}

export const USAGE =
  'Usage: node dist/scripts/project-collections.js <organization id> <file>';

/** Returns the process exit code. */
export async function main(
  args: string[],
  err: (line: string) => void = console.error,
  out: (line: string) => void = console.log,
): Promise<number> {
  const [orgId, file] = args;
  if (!orgId || !file || args.length > 2) {
    err(USAGE);
    return 2;
  }
  await getPreparedRedisProvider();
  const appConfig = await loadAppConfig();
  const mongo = usesMongo() ? new MongoService(appConfig.mongo) : undefined;
  await mongo?.initialize();
  await initDocStore(process.env.APP_VERSION ?? 'dev', { jobs: false });
  try {
    // A file, not the output: log lines go there too.
    const found = await projectCollections(orgId);
    writeFileSync(file, JSON.stringify(found), { mode: 0o600 });
    out(`Wrote ${found.projects.length} project collection(s) to ${file}.`);
    return 0;
  } catch (error) {
    err(error instanceof Error ? error.message : String(error));
    return 1;
  } finally {
    await mongo?.destroy();
    await closeAllRedisProviders();
  }
}

if (require.main === module) {
  main(process.argv.slice(2)).then(
    (code) => process.exit(code),
    (error: unknown) => {
      console.error(error instanceof Error ? error.message : String(error));
      process.exit(1);
    },
  );
}
