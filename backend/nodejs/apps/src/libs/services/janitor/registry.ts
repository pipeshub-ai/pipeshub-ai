import { JANITOR_TASK_NAME } from '../../janitor/data-retention';
import { createTtlSweepTask } from '../ttl-sweeper.service';
import { createFileVersionsTask } from './file-versions.task';
import { nodeHeartbeatTask } from './heartbeat';
import { createChatJanitorTasks } from '../../../modules/enterprise_search/lifecycle';
import { mailLogTask } from './mail-log.task';
import { oauthAppsTask } from './oauth-apps.task';
import { createUserActivitiesTask } from './user-activities.task';
import { createUserPurgeTask } from '../../../modules/user_management/janitor/user-purge.task';
import { createGroupPurgeTask } from '../../../modules/user_management/janitor/group-purge.task';
import { createOrgPurgeTask } from '../../../modules/user_management/janitor/org-purge.task';
import type { JanitorDeps, JanitorTask } from './types';

/** The shared Node tasks, in the order each tick runs them; add new shared tasks here. */
export function ossJanitorTasks(deps: JanitorDeps): JanitorTask[] {
  return [
    createTtlSweepTask(deps.logger),
    nodeHeartbeatTask,
    ...(deps.appConfig
      ? createChatJanitorTasks({ appConfig: deps.appConfig, kv: deps.kv })
      : []),
    createFileVersionsTask(deps),
    createUserActivitiesTask(),
    mailLogTask,
    oauthAppsTask,
    createUserPurgeTask(deps.kv),
    createGroupPurgeTask(),
    createOrgPurgeTask(),
  ];
}

let registeredNames: readonly string[] = [];

/** Names of the Node tasks this process runs (for the status endpoint when the store cannot list keys). */
export const registeredJanitorTaskNames = (): readonly string[] =>
  registeredNames;

/** The shared tasks, then the edition's; a bad or duplicate name throws at start. Unavailable tasks are dropped. */
export function buildJanitorTasks(
  deps: JanitorDeps,
  edition: { janitorTasks?(deps: JanitorDeps): JanitorTask[] } = {},
): JanitorTask[] {
  const tasks = [...ossJanitorTasks(deps), ...(edition.janitorTasks?.(deps) ?? [])];
  const seen = new Set<string>();
  for (const task of tasks) {
    if (!JANITOR_TASK_NAME.test(task.name))
      throw new Error(
        `janitor task name ${JSON.stringify(task.name)} is not camelCase (${JANITOR_TASK_NAME.source})`,
      );
    if (seen.has(task.name))
      throw new Error(`two janitor tasks are named ${JSON.stringify(task.name)}`);
    seen.add(task.name);
  }
  const available = tasks.filter((t) => t.available());
  registeredNames = available.map((t) => t.name);
  return available;
}
