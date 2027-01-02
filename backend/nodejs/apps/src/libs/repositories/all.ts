import { DocStoreNotReady, mongoFallbacks } from './store-select';
import { Logger } from '../services/logger.service';
import { getActivityRepository } from './activity';
import { getConnectorsConfigRepository } from './connectors-config';
import { getCitationVerificationReader } from './citation-verification';
import { getConversationRepository } from './conversation';
import { getCredentialRepository } from './credential';
import { getDashboardRepository } from './dashboard';
import { getDelegationRepository } from './delegation';
import { getDocumentRepository } from './document';
import { getGroupRepository } from './group';
import { getIdentityPort } from './identity';
import { getIdentityLookup } from './identity-lookup';
import { getItemPinRepository } from './item-pin';
import { getMailLogRepository } from './mail-log';
import { getNotificationRepository } from './notification';
import { getOAuthAppRepository } from './oauth-app';
import { getOAuthTokenRepository } from './oauth-token';
import { getOrgRepository } from './org';
import { getOrgAuthConfigRepository } from './org-auth-config';
import { getOrgEraseRepository } from './org-erase';
import { getOrgMetricsJobRepository } from './org-metrics-job';
import { getOutboxRepository } from './outbox';
import { getPictureRepository } from './picture';
import { getProjectRepository } from './project';
import { getPromptRepository } from './prompt';
import { getResetLinkRepository } from './reset-link';
import { getSemanticSearchRepository } from './semantic-search';
import { getSessionFamilyRepository } from './session-family';
import { getSlackThreadRepository } from './slack-thread';
import { getSlackUserLinkRepository } from './slack-user-link';
import { getUsedAddressRepository } from './used-address';
import { getUserRepository } from './user';

/** Every repository, by directory. A test keeps this list equal to the directories. */
export const REPOSITORIES: Record<string, () => unknown> = {
  activity: getActivityRepository,
  'connectors-config': getConnectorsConfigRepository,
  'citation-verification': getCitationVerificationReader,
  conversation: getConversationRepository,
  credential: getCredentialRepository,
  dashboard: getDashboardRepository,
  delegation: getDelegationRepository,
  document: getDocumentRepository,
  group: getGroupRepository,
  identity: getIdentityPort,
  'item-pin': getItemPinRepository,
  'identity-lookup': getIdentityLookup,
  'mail-log': getMailLogRepository,
  notification: getNotificationRepository,
  'oauth-app': getOAuthAppRepository,
  'oauth-token': getOAuthTokenRepository,
  org: getOrgRepository,
  'org-auth-config': getOrgAuthConfigRepository,
  // MongoDB only for now: null on PostgreSQL, where the org purge does not run.
  'org-erase': getOrgEraseRepository,
  'org-metrics-job': getOrgMetricsJobRepository,
  outbox: getOutboxRepository,
  picture: getPictureRepository,
  project: getProjectRepository,
  prompt: getPromptRepository,
  'reset-link': getResetLinkRepository,
  'semantic-search': getSemanticSearchRepository,
  'session-family': getSessionFamilyRepository,
  'slack-thread': getSlackThreadRepository,
  'slack-user-link': getSlackUserLinkRepository,
  'used-address': getUsedAddressRepository,
  user: getUserRepository,
};

/** Under `DOC_STORE=postgres`: names every repository that has no PostgreSQL implementation yet. Throws if any. */
export function assertAllRepositoriesReady(): void {
  const missing: string[] = [];
  for (const [name, get] of Object.entries(REPOSITORIES)) {
    try {
      get();
    } catch (e) {
      if (!(e instanceof DocStoreNotReady)) throw e;
      missing.push(name);
    }
  }
  if (missing.length)
    throw new Error(
      `DOC_STORE=postgres, but these repositories have no PostgreSQL implementation yet: ${missing.join(', ')}`,
    );
  if (mongoFallbacks.size)
    Logger.getInstance({ service: 'DocStore' }).error(
      'MIXED STORE (DOC_STORE_MONGO_REPOS): these repositories are read and written on Mongo, not PostgreSQL. For testing only.',
      { repositories: [...mongoFallbacks].sort() },
    );
}
