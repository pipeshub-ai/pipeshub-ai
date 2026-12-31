'use client'

import React, { useState } from "react";
import Image from "next/image";
import { MaterialIcon } from "./MaterialIcon";
import { useThemeAppearance } from '@/app/components/theme-provider';

/**
 * ConnectorIcon component renders custom SVG icons for connectors with MaterialIcon fallback
 *
 * Features:
 * - Uses custom brand SVG icons from /public/icons/connectors/ when available
 * - Falls back to Material Icons when SVG doesn't exist
 * - Forces all SVGs to requested size for consistency (ignores native dimensions)
 * - Always shows brand colors for SVG icons (color prop ignored for SVGs)
 * - Type-safe with ConnectorType union
 *
 * @example
 * <ConnectorIcon type="slack" size={16} />
 * <ConnectorIcon type="jira" size={16} color="var(--slate-11)" />
 */

export type ConnectorType =
  // Communication & Collaboration
  | 'slack'
  | 'teams'
  | 'zoom'
  | 'gmail'
  | 'outlook'
  | 'google-meet'
  | 'google-calendar'
  // Cloud Storage & Drives
  | 'google-drive'
  | 'onedrive'
  | 'dropbox'
  | 'box'
  | 'amazon-s3'
  | 'gcs'
  | 'minio'
  | 'cloudflare-r2'
  | 'azure-blob'
  | 'azure-files'
  | 'azure-fileshares'
  | 'local-fs'
  | 'localfs'
  | 'nextcloud'
  | 'smb'
  | 'cifs'
  // Document & Knowledge
  | 'notion'
  | 'confluence'
  | 'bookstack'
  | 'drupal-wiki'
  /** PipesHub Collections / KB — backend `Connectors.KNOWLEDGE_BASE` = `"KB"` */
  | 'kb'
  | 'knowledge-base'
  | 'google-docs'
  | 'google-sheets'
  | 'google-slides'
  | 'google-forms'
  | 'ms-onenote'
  | 'microsoft-learn'
  // Project & Issue Tracking
  | 'jira'
  | 'linear'
  | 'monday'
  | 'gitlab'
  | 'github'
  | 'servicenow'
  | 'todoist'
  | 'zendesk'
  | 'zammad'
  // Enterprise & Admin
  | 'sharepoint'
  | 'sharepoint-online'
  | 'google-admin'
  | 'google-cloud'
  | 'salesforce'
  // Databases
  | 'postgresql'
  | 'mariadb'
  | 'snowflake'
  | 'airtable'
  // Media & Other
  | 'youtube'
  | 'rss'
  | 'seek'
  | 'frame'
  | 'vector'
  | 'clickup'
  | 'redshift'
  | 'lumos'
  // MCP / AI tools
  | 'exa'
  | 'context7'
  | 'huggingface'
  | 'atlassian'
  | 'discord'
  | 'posthog'
  | 'brave'
  // A repository the run fetched (ADR-RUN-01 D3): its files are cited as sources
  | 'repository'
  | 'stripe'
  | 'paypal'
  | 'vercel'
  | 'docusign'
  | 'okta'
  | 'hubspot'
  | 'zapier'
  | 'trello'
  | 'cloudflare'
  | 'egnyte'
  | 'intercom'
  | 'granola'
  | 'fireflies'
  | 'fathom'
  | 'lucid'
  | 'miro'
  | 'canva'
  | 'instantly'
  | 'smartlead'
  | 'apollo'
  | 'zapmail'
  | 'clay'
  | 'attio'
  // Generic / Fallback
  | 'custom-source'
  | 'web'
  | 'api'
  | 'generic';

interface ConnectorIconProps {
  /** Connector type (determines which icon to show) */
  type: ConnectorType | string;
  /** Icon size in pixels (default: 16) */
  size?: number;
  /** Color for Material Icon fallback only (ignored for SVG icons) */
  color?: string;
  /** Additional inline styles */
  style?: React.CSSProperties;
}

/**
 * Icon mapping configuration
 * - svg: Path to custom SVG icon (null if doesn't exist yet)
 * - fallback: Material Icon name to use when SVG is unavailable
 */
const CONNECTOR_ICONS_BASE_PATH = '/icons/connectors';
// Helper to build full path
const svg = (name: string) => `${CONNECTOR_ICONS_BASE_PATH}/${name}.svg`;

export const CONNECTOR_ICONS: Record<ConnectorType, { svg: string | null; fallback: string; needDarkModeInvert?: boolean }> = {
  // Communication & Collaboration
  'slack': { svg: svg('slack'), fallback: 'tag' },
  'teams': { svg: svg('teams'), fallback: 'groups' },
  'zoom': { svg: svg('zoom'), fallback: 'videocam' },
  'gmail': { svg: svg('gmail'), fallback: 'mail' },
  'outlook': { svg: svg('outlook'), fallback: 'mail' },
  'google-meet': { svg: svg('meet'), fallback: 'videocam' },
  'google-calendar': { svg: svg('calendar'), fallback: 'calendar_today' },
  // Cloud Storage & Drives
  'google-drive': { svg: svg('drive'), fallback: 'cloud' },
  'onedrive': { svg: svg('onedrive'), fallback: 'cloud_upload' },
  'dropbox': { svg: svg('dropbox'), fallback: 'cloud_upload' },
  'box': { svg: svg('box'), fallback: 'inventory_2' },
  'amazon-s3': { svg: svg('s3'), fallback: 'cloud' },
  'gcs': { svg: svg('gcs'), fallback: 'cloud' },
  'minio': { svg: svg('minio'), fallback: 'cloud' },
  'cloudflare-r2': { svg: svg('cloudflarer2'), fallback: 'cloud' },
  'azure-blob': { svg: svg('azureblob'), fallback: 'cloud' },
  'azure-files': { svg: svg('azurefiles'), fallback: 'folder_shared' },
  'azure-fileshares': { svg: svg('azurefiles'), fallback: 'folder_shared' },
  'local-fs': { svg: `${CONNECTOR_ICONS_BASE_PATH}/local-fs.png`, fallback: 'folder', needDarkModeInvert: true },
  'localfs': { svg: `${CONNECTOR_ICONS_BASE_PATH}/local-fs.png`, fallback: 'folder', needDarkModeInvert: true },
  'nextcloud': { svg: svg('nextcloud'), fallback: 'cloud' },
  'smb': { svg: svg('smb'), fallback: 'folder_shared' },
  'cifs': { svg: svg('cifs'), fallback: 'folder_shared' },
  // Document & Knowledge
  'notion': { svg: svg('notion'), fallback: 'description' },
  'confluence': { svg: svg('confluence'), fallback: 'article' },
  'bookstack': { svg: svg('bookstack'), fallback: 'menu_book' },
  'drupal-wiki': { svg: svg('drupalwiki'), fallback: 'menu_book' },
  'google-docs': { svg: svg('docs'), fallback: 'description' },
  'google-sheets': { svg: svg('sheets'), fallback: 'table_chart' },
  'google-slides': { svg: svg('slides'), fallback: 'slideshow' },
  'google-forms': { svg: svg('forms'), fallback: 'quiz' },
  'ms-onenote': { svg: svg('ms-onenote'), fallback: 'note' },
  'microsoft-learn': { svg: svg('microsoft-learn'), fallback: 'menu_book' },
  'kb': { svg: svg('kb'), fallback: 'folder' },
  'knowledge-base': { svg: svg('kb'), fallback: 'folder' },
  // Project & Issue Tracking (keys sorted A–Z)
  'github': { svg: svg('github'), fallback: 'code', needDarkModeInvert: true },
  'gitlab': { svg: svg('gitlab'), fallback: 'code' },
  'jira': { svg: svg('jira'), fallback: 'bug_report' },
  'linear': { svg: svg('linear'), fallback: 'view_kanban', needDarkModeInvert: true },
  'monday': { svg: svg('monday'), fallback: 'view_kanban' },
  'servicenow': { svg: svg('servicenow'), fallback: 'build' },
  'todoist': { svg: svg('todoist'), fallback: 'checklist' },
  'zendesk': { svg: svg('zendesk'), fallback: 'support' },
  'zammad': { svg: svg('zammad'), fallback: 'support_agent' },
  // Enterprise & Admin
  'sharepoint': { svg: svg('sharepoint'), fallback: 'share' },
  'sharepoint-online': { svg: svg('sharepoint'), fallback: 'share' },
  'google-admin': { svg: svg('google-admin'), fallback: 'admin_panel_settings' },
  'google-cloud': { svg: svg('gcs'), fallback: 'cloud' },
  'salesforce': { svg: svg('salesforce'), fallback: 'cloud' },
  // Databases
  'postgresql': { svg: svg('postgresql'), fallback: 'storage' },
  'mariadb': { svg: svg('mariadb'), fallback: 'storage' },
  'snowflake': { svg: svg('snowflake'), fallback: 'ac_unit' },
  'airtable': { svg: svg('airtable'), fallback: 'grid_view' },
  // Media & Other
  'youtube': { svg: svg('yt'), fallback: 'smart_display' },
  'rss': { svg: svg('rss'), fallback: 'rss_feed' },
  'seek': { svg: svg('seek'), fallback: 'search' },
  'frame': { svg: svg('frame'), fallback: 'frame_inspect' },
  'vector': { svg: svg('vector'), fallback: 'data_array' },
  'clickup': { svg: svg('clickup'), fallback: 'task_alt' },
  'redshift': { svg: svg('redshift'), fallback: 'storage' },
  'lumos': { svg: svg('lumos'), fallback: 'manage_accounts' },
  // MCP / AI tools
  'exa': { svg: svg('exa'), fallback: 'travel_explore' },
  'context7': { svg: svg('context7'), fallback: 'menu_book' },
  'huggingface': { svg: svg('huggingface'), fallback: 'smart_toy' },
  'atlassian': { svg: svg('atlassian'), fallback: 'account_tree' },
  'discord': { svg: null, fallback: 'forum' },
  'posthog': { svg: svg('posthog'), fallback: 'insights' },
  'brave': { svg: svg('brave'), fallback: 'travel_explore' },
  'repository': { svg: null, fallback: 'code' },
  'stripe': { svg: svg('stripe'), fallback: 'payments' },
  'paypal': { svg: svg('paypal'), fallback: 'payments' },
  'vercel': { svg: svg('vercel'), fallback: 'code' },
  'docusign': { svg: svg('docusign'), fallback: 'draw' },
  'okta': { svg: svg('okta'), fallback: 'badge' },
  'hubspot': { svg: svg('hubspot'), fallback: 'hub' },
  'zapier': { svg: svg('zapier'), fallback: 'bolt' },
  'trello': { svg: svg('trello'), fallback: 'view_kanban' },
  'cloudflare': { svg: svg('cloudflare'), fallback: 'cloud' },
  'egnyte': { svg: svg('egnyte'), fallback: 'folder_shared', needDarkModeInvert: true },
  'intercom': { svg: svg('intercom'), fallback: 'support_agent', needDarkModeInvert: true },
  'granola': { svg: svg('granola'), fallback: 'sticky_note_2' },
  // Fireflies publishes its logomark as a PNG only
  'fireflies': { svg: `${CONNECTOR_ICONS_BASE_PATH}/fireflies.png`, fallback: 'graphic_eq' },
  'fathom': { svg: svg('fathom'), fallback: 'videocam' },
  'lucid': { svg: svg('lucid'), fallback: 'schema', needDarkModeInvert: true },
  'miro': { svg: svg('miro'), fallback: 'dashboard', needDarkModeInvert: true },
  'canva': { svg: svg('canva'), fallback: 'palette' },
  'instantly': { svg: svg('instantly'), fallback: 'mail' },
  'smartlead': { svg: `${CONNECTOR_ICONS_BASE_PATH}/smartlead.png`, fallback: 'mail' },
  'apollo': { svg: svg('apollo'), fallback: 'search' },
  'zapmail': { svg: svg('zapmail'), fallback: 'mail', needDarkModeInvert: true },
  'clay': { svg: `${CONNECTOR_ICONS_BASE_PATH}/clay.png`, fallback: 'hub' },
  'attio': { svg: `${CONNECTOR_ICONS_BASE_PATH}/attio.png`, fallback: 'contacts', needDarkModeInvert: true },
  // Generic / Fallback
  'custom-source': { svg: svg('customsource'), fallback: 'code' },
  'web': { svg: svg('web'), fallback: 'language' },
  // API toolsets (admin-uploaded OpenAPI specs)
  'api': { svg: null, fallback: 'api' },
  'generic': { svg: svg('default'), fallback: 'extension' },
};

/**
 * Ordered fuzzy-match rules: [pattern, ConnectorType].
 * More specific patterns come first to prevent false matches.
 * Patterns are matched via .includes() against normalized input.
 */
const FUZZY_MATCH_RULES: Array<[string, ConnectorType, boolean?]> = [
  // Chat groups of API actions (`api_action:<instanceId>`).
  ['api-action:', 'api'],
  // Before the vendors: some callers look up type and name together ("Custom Source GitHub feed"), or drop the space.
  ['custom-source', 'custom-source'], ['customsource', 'custom-source'],
  // Google suite — specific first (google-cloud-storage before google-cloud)
  ['google-cloud-storage', 'gcs'],
  ['google-drive', 'google-drive'], ['gdrive', 'google-drive'],
  ['google-docs', 'google-docs'], ['google-forms', 'google-forms'],
  ['google-meet', 'google-meet'], ['google-sheets', 'google-sheets'],
  ['google-slides', 'google-slides'], ['google-admin', 'google-admin'],
  ['google-cloud', 'google-cloud'], ['google-calendar', 'google-calendar'],
  ['gmail', 'gmail'],
  // Microsoft suite — specific first
  ['sharepointonline', 'sharepoint-online'], ['sharepoint-online', 'sharepoint-online'],
  ['sharepoint', 'sharepoint'],
  ['onedrive', 'onedrive'], ['outlook', 'outlook'],
  ['onenote', 'ms-onenote'], ['ms-note', 'ms-onenote'],
  // GitHub before Teams — "github-teams" / "githubteams" contain "teams"
  ['github-teams', 'github'], ['githubteams', 'github'], ['github', 'github'],
  ['teams', 'teams'],
  ['zoom', 'zoom'],
  // Cloud storage
  ['azure-files', 'azure-files'],
  ['amazon-s3', 'amazon-s3'], ['aws-s3', 'amazon-s3'], ['s3', 'amazon-s3'],
  ['azure-fileshare', 'azure-fileshares'], ['azure-blob', 'azure-blob'],
  ['azure-storage', 'azure-blob'],
  ['local-filesystem', 'local-fs'], ['local-fs', 'local-fs'], ['localfs', 'local-fs'],
  ['local-files', 'local-fs'],
  ['dropbox', 'dropbox'], ['smartlead', 'smartlead', true], ['box', 'box'],
  ['minio', 'minio'], ['nextcloud', 'nextcloud'],
  ['cloudflare-r2', 'cloudflare-r2'], ['cloudflarer2', 'cloudflare-r2'],
  ['network-drive', 'smb'], ['smb3', 'smb'], ['smb2', 'smb'], ['smb', 'smb'],
  ['cifs', 'cifs'],
  // Dev tools & project tracking
  ['linear', 'linear'],
  ['monday.com', 'monday'],
  ['jira', 'jira'], ['confluence', 'confluence'],
  ['gitlab', 'gitlab'], ['slack', 'slack'],
  ['servicenow', 'servicenow'], ['service-now', 'servicenow'],
  ['zendesk', 'zendesk'], ['zammad', 'zammad'],
  // Databases
  ['snowflake', 'snowflake'], ['postgresql', 'postgresql'], ['postgres', 'postgresql'],
  ['mariadb', 'mariadb'], ['airtable', 'airtable'],
  // Document & Knowledge
  ['notion', 'notion'], ['bookstack', 'bookstack'],
  ['drupal', 'drupal-wiki'],
  // Media & Other
  ['youtube', 'youtube'], ['rss', 'rss'],
  ['seek', 'seek'], ['frame', 'frame'], ['vector', 'vector'],
  // MCP / AI tools
  ['atlassian', 'atlassian'], ['rovo', 'atlassian'],
  ['exa', 'exa'], ['discord', 'discord'], ['posthog', 'posthog'],
  ['hugging-face', 'huggingface'], ['huggingface', 'huggingface'],
  ['brave', 'brave'],
  ['stripe', 'stripe'],
  ['paypal', 'paypal'],
  ['vercel', 'vercel'],
  ['docusign', 'docusign'], ['okta', 'okta'],
  ['hubspot', 'hubspot'],
  ['zapier', 'zapier'],
  ['trello', 'trello'],
  ['cloudflare', 'cloudflare'],
  ['egnyte', 'egnyte'],
  // Whole-word only (third item), so `fathom` doesn't match inside "Unfathomable Drive".
  ['intercom', 'intercom', true],
  ['granola', 'granola', true],
  ['fireflies', 'fireflies', true],
  ['fathom', 'fathom', true],
  ['lucid', 'lucid'],
  ['miro', 'miro'],
  ['canva', 'canva'],
  ['instantly', 'instantly', true],
  ['apollo', 'apollo', true],
  ['attio', 'attio', true],
  ['zapmail', 'zapmail', true],
  // Broad fallbacks (last — only match if nothing specific matched)
  // Google toolset slugs are bare (`docs`, `sheets`); check them before the `google` catch-all.
  ['docs', 'google-docs'], ['sheets', 'google-sheets'],
  ['google', 'google-drive'], ['microsoft', 'sharepoint'], ['365', 'sharepoint'],
  ['azure', 'azure-blob'], ['drive', 'google-drive'],
  ['calendar', 'google-calendar'],
  ['web', 'web'],
  ['clickup', 'clickup'], ['click-up', 'clickup'],
  ['redshift', 'redshift'], ['red-shift', 'redshift'],
  ['lumos', 'lumos'],
  ['kb', 'kb'],
  ['knowledge-base', 'knowledge-base'],
];

// Matched against the whole name only: "Microsoft Forms" is not Google Forms.
const BARE_GOOGLE_NAMES = new Map<string, ConnectorType>([
  ['meet', 'google-meet'], ['forms', 'google-forms'], ['slides', 'google-slides'],
]);

/**
 * Resolve any arbitrary connector string to a ConnectorType.
 * Uses direct key match first, then fuzzy includes-based matching.
 */
export function resolveConnectorType(input: string): ConnectorType {
  if (!input) return 'generic';

  // Direct match
  if (input in CONNECTOR_ICONS) return input as ConnectorType;

  // Normalize: lowercase, replace spaces/underscores with hyphens
  const normalized = input.toLowerCase().replace(/[_\s]+/g, '-');
  if (normalized in CONNECTOR_ICONS) return normalized as ConnectorType;
  const bare = BARE_GOOGLE_NAMES.get(normalized);
  if (bare) return bare;

  // Fuzzy match
  const words = normalized.split(/[^a-z0-9]+/);
  for (const [pattern, type, wholeWord] of FUZZY_MATCH_RULES) {
    if (wholeWord ? words.includes(pattern) : normalized.includes(pattern)) return type;
  }

  return 'generic';
}

/**
 * Get icon config (svg path + material icon fallback) for any connector string.
 */
export function getConnectorIconConfig(input: string): { svg: string | null; fallback: string; needDarkModeInvert?: boolean; } {
  const type = resolveConnectorType(input);
  return CONNECTOR_ICONS[type];
}

export const ConnectorIcon = ({
  type,
  size = 16,
  color,
  style
}: ConnectorIconProps) => {
  const [imageError, setImageError] = useState(false);
  const { appearance } = useThemeAppearance();
  const isDarkMode = appearance === 'dark';

  const iconConfig = CONNECTOR_ICONS[type as ConnectorType] ?? getConnectorIconConfig(type);

  // Use SVG if available and no error occurred
  if (iconConfig.svg && !imageError) {
    const monochromeFilter = iconConfig.needDarkModeInvert
      ? (isDarkMode ? 'brightness(0) invert(1)' : 'brightness(0)')
      : undefined;

    return (
      <Image
        src={iconConfig.svg}
        alt={`${type} icon`}
        width={size}
        height={size}
        unoptimized
        onError={() => setImageError(true)}
        style={{
          objectFit: 'contain',
          display: 'inline-flex',
          filter: monochromeFilter,
          ...style
        }}
      />
    );
  }

  // Fallback to Material Icon
  return (
    <MaterialIcon
      name={iconConfig.fallback}
      size={size}
      color={color}
      style={style}
    />
  );
};
