import type { Container } from 'inversify';
import { EnterpriseSearchAgentContainer } from '../../src/modules/enterprise_search/container/es.container';
import { resetCitationTriggers } from '../../src/modules/enterprise_search/services/citation-verification-triggers';
import { resetVisibility } from '../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { useChatReaders } from '../../src/modules/enterprise_search/utils/chat-section-change';
import { configureHeldSources } from '../../src/modules/enterprise_search/utils/viewer-redaction';

/**
 * Undoes `EnterpriseSearchAgentContainer.initialize`, for a test that ran the real one. Without a container, `quiesce`
 * stops only the recordIndexed subscriber: with no broker here it retries until stopped, and its warnings would land in
 * later files' log assertions. The checks it wired for the whole process go too: a later file's chat would ask a database
 * no test connected, and wait for it.
 */
export async function forgetChatContainer(): Promise<void> {
  (EnterpriseSearchAgentContainer as unknown as { instance: Container | undefined }).instance = undefined;
  await EnterpriseSearchAgentContainer.quiesce();
  resetVisibility();
  configureHeldSources(undefined);
  useChatReaders(undefined);
  resetCitationTriggers();
}
