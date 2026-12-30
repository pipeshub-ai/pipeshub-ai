/**
 * The API as NODEJS_WORKERS processes behind the same ports. deployment/process_monitor.sh starts this file instead of
 * index.js when the setting is above 1; libs/services/api-processes.ts says how they work together.
 */
import path from 'path';
import { config } from 'dotenv';
import { applyStoreUmbrella } from './libs/config/storeUmbrella';
import { startApiProcesses } from './libs/services/api-processes';
import { Logger } from './libs/services/logger.service';
import { usesInProcessCache } from './libs/services/redis.service';

config({ quiet: true });
applyStoreUmbrella();
Logger.applyEnv();

let count = Number(process.env.NODEJS_WORKERS);
if (usesInProcessCache()) {
  Logger.getInstance().warn(
    'NODEJS_WORKERS is not used without Redis: live updates and stopping an answer would only reach one of the processes. Running one.',
  );
  count = 1;
}
startApiProcesses(count, path.join(__dirname, 'index.js'));
