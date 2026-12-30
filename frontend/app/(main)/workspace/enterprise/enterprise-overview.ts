import type { AvailableIn } from '@/app/components/ui/enterprise-badge';
import { ENTERPRISE_FEATURES, type EnterpriseFeature } from './enterprise-feature-pages';

export interface EnterpriseOverviewItem {
  /** Names its copy: `workspace.enterprise.overview.items.<key>.{name,description}`. */
  key: string;
  icon: string;
  /** The locked page that shows it, when there is one. */
  feature?: EnterpriseFeature;
  /** Listed on the Enterprise plan card, among what matters most to an admin deciding. */
  highlight?: boolean;
  /**
   * The Community Edition covers part of the same need, said in
   * `workspace.enterprise.overview.compare.communityHas.<key>`; otherwise it has nothing for it.
   */
  inCommunity?: boolean;
  /**
   * Business has it too: a license key bought online turns it on in this build. Otherwise only the
   * Enterprise Edition has it, and Business has what Community has.
   */
  inPro?: boolean;
}

export interface EnterpriseOverviewGroup {
  /** Names its heading: `workspace.enterprise.overview.groups.<key>`. */
  key: string;
  items: EnterpriseOverviewItem[];
}

const fromFeature = (
  key: string,
  feature: EnterpriseFeature,
  extra: Partial<EnterpriseOverviewItem> = {}
): EnterpriseOverviewItem => ({
  key,
  icon: ENTERPRISE_FEATURES[feature].icon,
  feature,
  ...extra,
});

/** Everything in the Enterprise Edition, Business's features among it, grouped by what an admin is trying to do. */
export const ENTERPRISE_OVERVIEW_GROUPS: EnterpriseOverviewGroup[] = [
  {
    key: 'scale',
    items: [
      fromFeature('tenants', 'tenants', { highlight: true }),
      fromFeature('scim', 'scim', { highlight: true, inCommunity: true }),
      fromFeature('webhooks', 'webhooks'),
      { key: 'collaborativeChat', icon: 'forum', inCommunity: true },
      { key: 'quickFilters', icon: 'filter_alt' },
    ],
  },
  {
    key: 'governance',
    items: [
      { key: 'permissionSync', icon: 'lock_person', inCommunity: true, inPro: true },
      // Without a key, PERSONAL_CONNECTOR_CAP in permission_sync_gate.py, once keys are required.
      { key: 'personalConnectors', icon: 'person_add', inCommunity: true, inPro: true },
      fromFeature('groups', 'groups', { highlight: true, inCommunity: true }),
      { key: 'toolApprovals', icon: 'rule' },
      { key: 'actOnBehalf', icon: 'badge' },
      { key: 'peoplesOwnApps', icon: 'apps' },
      { key: 'serviceAccountScopes', icon: 'manage_accounts' },
    ],
  },
  {
    key: 'security',
    items: [
      { key: 'samlSso', icon: 'key', inCommunity: true, inPro: true },
      { key: 'oidc', icon: 'key', inCommunity: true },
      fromFeature('auditLogs', 'auditLogs', { highlight: true }),
      fromFeature('agentActivity', 'agentActivity'),
    ],
  },
  {
    key: 'cost',
    items: [
      fromFeature('usage', 'usage', { highlight: true }),
      { key: 'indexingPriority', icon: 'low_priority' },
      { key: 'semanticCache', icon: 'cached' },
    ],
  },
];

export const ENTERPRISE_OVERVIEW_ITEMS = ENTERPRISE_OVERVIEW_GROUPS.flatMap((group) => group.items);

/** Which plans have a feature in this table, for its lock: Business too when `inPro`. */
export function planOf(key: string): AvailableIn {
  const item = ENTERPRISE_OVERVIEW_ITEMS.find((i) => i.key === key);
  if (!item) throw new Error(`No plans-table entry named ${key}`);
  return item.inPro ? 'business' : 'enterprise';
}

/** What Business adds to Community, on its plan card. */
export const PRO_PLAN_ITEMS = ENTERPRISE_OVERVIEW_ITEMS.filter((item) => item.inPro);

/** What the Community Edition already has, on its plan card: `workspace.enterprise.overview.plans.community.items.<key>`. */
export const COMMUNITY_PLAN_ITEMS = ['search', 'agents', 'people', 'signIn'] as const;
