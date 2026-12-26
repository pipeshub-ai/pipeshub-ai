import type {
  ChatTitleReader,
  ChatTitleView,
} from '../../../../modules/agent-harness/ports/chat-titles';
import type { OrgMemberProfiles } from '../../../../modules/agent-harness/ports/org-members';
import { pickHarnessStore } from '../stores';
import { HarnessChatTitles, HarnessMemberProfiles } from './mongo';
import { PgChatTitles, PgMemberProfiles } from './pg';

export const createMemberProfiles = (): OrgMemberProfiles =>
  pickHarnessStore<OrgMemberProfiles>('agent-harness/audit-names', {
    mongo: () => new HarnessMemberProfiles(),
    postgres: () => new PgMemberProfiles(),
  });

export const createChatTitles = (view?: ChatTitleView): ChatTitleReader =>
  pickHarnessStore<ChatTitleReader>('agent-harness/audit-names', {
    mongo: () => new HarnessChatTitles(view),
    postgres: () => new PgChatTitles(view),
  });
