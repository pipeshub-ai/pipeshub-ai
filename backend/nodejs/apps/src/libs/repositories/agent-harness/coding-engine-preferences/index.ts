import type { CodingEnginePreferences } from '../../../../modules/agent-harness/ports/coding-engines';
import type {
  PersonalAgentMemoryOptIns,
  PersonalMemoryChoice,
} from '../../../../modules/agent-harness/ports/memory-store';
import { pickHarnessStore } from '../stores';
import { MongoCodingEnginePreferences } from './mongo';
import { PgCodingEnginePreferences } from './pg';

type PersonalChoices = CodingEnginePreferences &
  PersonalMemoryChoice &
  PersonalAgentMemoryOptIns;

export const createCodingEnginePreferences = (): PersonalChoices =>
  pickHarnessStore<PersonalChoices>('agent-harness/coding-engine-preferences', {
    mongo: () => new MongoCodingEnginePreferences(),
    postgres: () => new PgCodingEnginePreferences(),
  });
