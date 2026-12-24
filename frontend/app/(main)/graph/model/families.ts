import type { TFunction } from 'i18next';

// The kinds of link the explorer tells apart, in one place: the canvas, the chips, the details panel and the
// table all read these, so a colour, a word or a grouping cannot drift between them.

export type Family = 'calls' | 'types' | 'binds' | 'imports' | 'members';

/** Which end of a link the anchor is: `in` is a link that points at it (its callers), `out` one it makes. */
export type Side = 'in' | 'out';

/** In the order the groups are stacked and the chips are listed. */
export const FAMILIES: readonly Family[] = ['calls', 'types', 'binds', 'imports', 'members'];

/** Every edge type the server may show (the graph view's ALLOWED_EDGE_TYPES), by family. */
export const FAMILY_TYPES: Record<Family, readonly string[]> = {
  calls: ['CALLS', 'INDIRECT_CALL'],
  types: ['INHERITS', 'IMPLEMENTS', 'OVERRIDES'],
  // An implementation in one language bound to its declaration in another (JNI, pybind11): inferred, drawn like OVERRIDES.
  binds: ['BINDS'],
  imports: ['IMPORTS', 'IMPORTS_FROM', 'EXPORTS', 'RE_EXPORTS'],
  // How a class names its members and a file its definitions: structure, not behaviour, so off unless asked for.
  members: ['METHOD', 'DEFINES', 'CONTAINS'],
};

export const DEFAULT_FAMILIES: readonly Family[] = ['calls', 'types', 'binds', 'imports'];

export const SIDES: readonly Side[] = ['in', 'out'];

const FAMILY_OF: Record<string, Family> = Object.fromEntries(
  FAMILIES.flatMap((family) => FAMILY_TYPES[family].map((type) => [type, family])),
);

export const familyOf = (type: string): Family | null => FAMILY_OF[type] ?? null;

/** The Radix hue each family's lines and words are drawn in. Text uses step 11, lines step 10. */
export const FAMILY_HUE: Record<Family, string> = {
  calls: 'violet',
  types: 'orange',
  binds: 'orange',
  imports: 'blue',
  members: 'gray',
};

/**
 * The families a filter shows. An empty filter is the default set; otherwise a family is on when any of its types
 * is asked for, so a link that names only INHERITS still shows the inheritance group.
 */
export function enabledFamilies(edgeTypes: readonly string[]): Family[] {
  if (edgeTypes.length === 0) return [...DEFAULT_FAMILIES];
  const asked = new Set(edgeTypes);
  return FAMILIES.filter((family) => FAMILY_TYPES[family].some((type) => asked.has(type)));
}

/** The edge types to ask the server for, for one family under a filter: the filter's own, or the whole family. */
export function typesFor(family: Family, edgeTypes: readonly string[]): string[] {
  if (edgeTypes.length === 0) return [...FAMILY_TYPES[family]];
  const asked = new Set(edgeTypes);
  return FAMILY_TYPES[family].filter((type) => asked.has(type));
}

/**
 * The filter after a family is turned on or off. A family that stays keeps the types the filter named for it; one
 * turned on comes whole. The last family cannot be turned off: an empty filter means the default set, not nothing.
 */
export function toggleFamily(edgeTypes: readonly string[], family: Family): string[] {
  const current = enabledFamilies(edgeTypes);
  const next = current.includes(family) ? current.filter((f) => f !== family) : [...current, family];
  if (next.length === 0) return [...edgeTypes];
  const types = FAMILIES.filter((f) => next.includes(f)).flatMap((f) => (current.includes(f) ? typesFor(f, edgeTypes) : [...FAMILY_TYPES[f]]));
  // The default set is written as no filter at all, so a plain link stays plain; a narrower pick within it stays as written.
  const defaults = DEFAULT_FAMILIES.flatMap((f) => FAMILY_TYPES[f]);
  return types.length === defaults.length && defaults.every((t) => types.includes(t)) ? [] : types;
}

/** The filter that shows one family only. */
export const onlyFamily = (family: Family): string[] => [...FAMILY_TYPES[family]];

/** i18n key for how a link reads from one end: `out` "calls", `in` "called by". */
export const linkWordKey = (type: string, side: Side): string => `graph.link.${type}.${side}`;

/** How a link reads from one end. A type with no string of its own reads as its name in words (`belongsToTopic` becomes "belongs to topic"), never as a key. */
export const linkWord = (t: TFunction, type: string, side: Side): string =>
  t(linkWordKey(type, side), { defaultValue: type.replace(/([a-z])([A-Z])/g, '$1 $2').replace(/_/g, ' ').toLowerCase() });

/** i18n key for a group's heading: "Called by", "Calls", "Subtypes and overrides", … */
export const groupTitleKey = (family: Family, side: Side): string => `graph.group.${side}.${family}`;

export const familyLabelKey = (family: Family): string => `graph.family.${family}`;

/** What a node is, for colour and words: a knowledge record is a `folder` (the server flags it) or a `file`; any other node keeps its kind. */
export const nodeKind = (node: { kind?: string; properties?: Record<string, string | number | boolean> }): string | undefined =>
  node.kind === 'record' ? (node.properties?.isFolder === true || node.properties?.isFolder === 'true' ? 'folder' : 'file') : node.kind;

type KindLike = Parameters<typeof nodeKind>[0];

/** What a knowledge item is in its own system, as the server named it (`CONFLUENCE_SPACES`, `TICKET`), or nothing when it did not say. */
export const subTypeOf = (node: KindLike): string | undefined => {
  const sub = node.properties?.subType;
  return (node.kind === 'record' || node.kind === 'record_group' || node.kind === 'app') && typeof sub === 'string' && sub.trim() ? sub.trim() : undefined;
};

/** A system's own words for its things, so a person reads "Confluence space" or "ticket", never "record_group". */
const TYPE_WORDS: Record<string, string> = {
  // Containers (record groups).
  CONFLUENCE_SPACES: 'Confluence space', SLACK_CHANNEL: 'Slack channel', SLACK_THREAD: 'Slack thread', KB: 'collection',
  NOTION_WORKSPACE: 'Notion workspace', DRIVE: 'drive', PROJECT: 'project', SHAREPOINT_SITE: 'SharePoint site',
  SHAREPOINT_SUBSITE: 'SharePoint subsite', USER_GROUP: 'user group', SERVICENOWKB: 'ServiceNow knowledge base',
  SERVICENOW_CATEGORY: 'ServiceNow category', BUCKET: 'bucket', FILE_SHARE: 'file share', REPOSITORY: 'repository',
  MAILBOX: 'mailbox', GROUP_MAILBOX: 'group mailbox', WEB: 'website', SHELF: 'shelf', BOOK: 'book', CHAPTER: 'chapter',
  DRUPAL_WIKI_SPACE: 'Drupal wiki space', RSS_FEED: 'RSS feed', SALESFORCE_FILE: 'Salesforce file', SALESFORCE_ORG: 'Salesforce org',
  SQL_DATABASE: 'database', SQL_NAMESPACE: 'schema', STAGE: 'stage',
  // Items (records).
  FILE: 'file', CODE_FILE: 'code file', ATTACHMENT: 'attachment', WEBPAGE: 'web page', WEBPAGE_COMMENT: 'page comment',
  DATABASE: 'database', DATASOURCE: 'data source', MESSAGE: 'message', MAIL: 'email', GROUP_MAIL: 'group email',
  TICKET: 'ticket', COMMENT: 'comment', INLINE_COMMENT: 'inline comment', CONFLUENCE_PAGE: 'Confluence page',
  CONFLUENCE_BLOGPOST: 'Confluence blog post', SHAREPOINT_PAGE: 'SharePoint page', SHAREPOINT_LIST: 'SharePoint list',
  SHAREPOINT_LIST_ITEM: 'SharePoint list item', SHAREPOINT_DOCUMENT_LIBRARY: 'SharePoint library', LINK: 'link',
  RELEASE: 'release', ITERATION: 'sprint', PULL_REQUEST: 'pull request', MEETING: 'meeting', PRODUCT: 'product',
  DEAL: 'deal', CASE: 'case', TASK: 'task', ARTIFACT: 'artifact',
};

/** Connector names as their makers write them, for the app a connector is installed as. */
const BRANDS: Record<string, string> = {
  GITHUB: 'GitHub', GITLAB: 'GitLab', CONFLUENCE: 'Confluence', JIRA: 'Jira', SLACK: 'Slack', NOTION: 'Notion',
  SHAREPOINT: 'SharePoint', ONEDRIVE: 'OneDrive', GOOGLE_DRIVE: 'Google Drive', GMAIL: 'Gmail', OUTLOOK: 'Outlook',
  SERVICENOW: 'ServiceNow', ZENDESK: 'Zendesk', SALESFORCE: 'Salesforce', LINEAR: 'Linear', DROPBOX: 'Dropbox', BOX: 'Box',
};

/** The knowledge graph's kinds in words; a person is one word whether or not they have an account. */
const KNOWLEDGE_KIND_WORDS: Record<string, string> = {
  record_group: 'group', topic: 'topic', category: 'category', subcategory: 'subcategory', department: 'department',
  language: 'language', named_entity: 'named entity', user: 'person', person: 'person', team: 'team', group: 'group',
  role: 'role',
};

const spoken = (raw: string): string => raw.trim().replace(/[_\s-]+/g, ' ').toLowerCase();

/** One item's type in words: "Confluence space", "ticket", "web page"; a type not listed reads as its name in words, never as a key. */
export const typeWord = (t: TFunction, kind: string | undefined, sub: string): string => {
  const key = sub.trim().toUpperCase().replace(/[\s-]+/g, '_');
  if (kind === 'app') {
    // An app of the built-in collections says so; a connector keeps its name ("GitHub Teams connector"), the maker's way of writing it first.
    if (key === 'KB') return t('graph.knowledge.connector.KB', { defaultValue: 'collection' });
    const [first, ...rest] = sub.trim().split(/[\s_-]+/);
    const head = BRANDS[first.toUpperCase()] ?? first.replace(/^./, (c) => c.toUpperCase());
    const tail = rest.map((w) => (w === w.toUpperCase() ? w.charAt(0) + w.slice(1).toLowerCase() : w));
    return t(`graph.knowledge.connector.${key}`, { defaultValue: `${[BRANDS[key] ?? head, ...(BRANDS[key] ? [] : tail)].join(' ')} connector` });
  }
  return t(`graph.knowledge.type.${key}`, { defaultValue: TYPE_WORDS[key] ?? spoken(sub) });
};

/** What colours a node and groups it in the legend: its kind, or for a knowledge item its type (a ticket is not drawn as a page). */
export const kindKey = (node: KindLike): string | undefined => {
  const base = nodeKind(node);
  const sub = subTypeOf(node);
  if (!sub || base === 'folder' || node.kind === 'app') return base;
  const key = sub.toUpperCase();
  return key === 'FILE' ? base : `${node.kind}:${key}`;
};

/** The kind as a person reads it: a folder stays a folder, a knowledge item says what it is in its system, and a code node shows as the server names it. */
export const kindWord = (t: TFunction, node: KindLike): string | undefined => {
  const kind = nodeKind(node);
  if (kind === 'folder') return t('graph.knowledge.folder');
  const sub = subTypeOf(node);
  if (sub) return typeWord(t, node.kind, sub);
  const word = kind ? KNOWLEDGE_KIND_WORDS[kind] : undefined;
  if (word) return t(`graph.knowledge.kind.${kind}`, { defaultValue: word });
  return kind === 'file' ? t('graph.knowledge.file') : kind;
};
