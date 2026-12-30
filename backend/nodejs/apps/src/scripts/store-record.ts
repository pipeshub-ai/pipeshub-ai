#!/usr/bin/env node
/**
 * Run by process_monitor.sh before any service starts: exit 78 when the configured stores differ from the recorded ones
 * (libs/config/store-record.ts). Any other failure exits 1, which the monitor reports and starts anyway.
 */
import { config } from 'dotenv';

import { checkStores } from '../libs/config/store-record';

config({ quiet: true });
const { refusal, warning } = checkStores(process.env);
if (warning) process.stderr.write(`WARNING: ${warning}\n`);
if (refusal) {
  process.stderr.write(`${refusal}\n`);
  process.exitCode = 78;
}
