'use client';

/** What a step without typed facts looked for, and the web pages it found or read, shown on its row. */

import React, { useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { MessagePart } from '../../types';
import { redactText } from '../../approval-preview';
import { safeLink, toolResultView } from '../../tool-result-view';
import { argsText, isSkillTool, isWebTool, skillDisplayName } from '../../utils/tool-display';

export interface StepSite {
  url: string;
  host: string;
  title: string;
}

function hostOf(url: string | undefined): string | undefined {
  const link = safeLink(url);
  return link ? new URL(link).hostname.replace(/^www\./, '') : undefined;
}

/** The pages a web search found, or the page a fetch read, each once. */
export function stepSites(part: Pick<MessagePart, 'toolName' | 'status' | 'resultView'>): StepSite[] {
  if (part.status !== 'completed' || !isWebTool(part.toolName)) return [];
  const view = toolResultView(part.resultView);
  if (!view) return [];
  const pages = view.kind === 'records' ? view.rows.map((row) => ({ url: row.url, title: row.cells[0] })) : [{ url: view.url, title: view.fields[0]?.value }];
  const seen = new Set<string>();
  return pages.flatMap(({ url, title }) => {
    const host = hostOf(url);
    if (!url || !host || seen.has(url)) return [];
    seen.add(url);
    return [{ url, host, title: title || host }];
  });
}

/** What the call was about, in a few words: the search's own words, the page, the skill or the file; null when unknown. */
export function stepSubject(part: MessagePart): string | null {
  const tool = part.toolName?.replace(/^dynamic__/, '');
  if (!tool || !part.args) return null;
  if (tool === 'fetch_url') {
    const view = part.status === 'completed' ? toolResultView(part.resultView) : null;
    if (view?.kind === 'fields' && view.fields[0]?.value) return view.fields[0].value;
    const host = hostOf(argsText(part.args, 'url'));
    // `refN.xyz` stands for a page of an earlier search: a name only the model knows.
    return host && !/^ref\d+\.xyz$/.test(host) ? host : null;
  }
  if (isSkillTool(tool)) {
    const skill = argsText(part.args, 'name');
    return skill ? skillDisplayName(skill) : null;
  }
  if (tool.startsWith('artifacts__')) return argsText(part.args, 'name') ?? null;
  const query = tool.includes('sql') ? undefined : argsText(part.args, 'query');
  return query ? `“${redactText(query).text}”` : null;
}

/** One line of what came of a step: its summary's first line. A step that reads documents also names them, from the
 * moment it starts: its summaries list them under that line. */
export function stepOutcome(part: MessagePart): string {
  const reads = /fetch_(full_)?record$/.test(part.toolName ?? '');
  const summary = part.status === 'completed' ? part.resultSummary : reads && part.status === 'running' ? part.argsSummary : undefined;
  const [first = '', ...listed] = redactText(summary ?? '').text.trim().split('\n');
  const names = reads ? listed.filter((line) => line.startsWith('- ')).map((line) => line.slice(2)) : [];
  return names.length > 0 ? `${first}: ${names.join(', ')}` : first;
}

const SHOWN = 5;
// The letter's tint, by site, so the same site looks the same in every step.
const TINTS = ['blue', 'green', 'amber', 'plum', 'cyan', 'tomato'];
const tintOf = (host: string): string => TINTS[(host.charCodeAt(0) + host.length) % TINTS.length];

/**
 * The sites as chips, each a link to its page. A site is marked by its first letter: fetching its icon would tell the
 * site, or an icon service, what the person asked about.
 */
export function StepSites({ sites }: { sites: StepSite[] }) {
  const { t } = useTranslation();
  const [all, setAll] = useState(false);
  const shown = all ? sites : sites.slice(0, SHOWN);
  return (
    <Flex wrap="wrap" gap="1" mt="1" data-testid="step-sites">
      {shown.map((site, i) => (
        <a
          key={site.url}
          href={site.url}
          target="_blank"
          rel="noopener noreferrer"
          title={site.title}
          className="trail-site"
          style={{ animationDelay: `${(i % SHOWN) * 40}ms` }}
        >
          <span
            aria-hidden="true"
            className="trail-site-mark"
            style={{ color: `var(--${tintOf(site.host)}-11)`, backgroundColor: `var(--${tintOf(site.host)}-a4)` }}
          >
            {site.host.charAt(0).toUpperCase()}
          </span>
          <span className="trail-site-host">{site.host}</span>
        </a>
      ))}
      {sites.length > shown.length ? (
        <button
          type="button"
          className="trail-site"
          aria-label={t('outsideAccess.showAll', { n: sites.length })}
          onClick={() => setAll(true)}
        >
          +{sites.length - shown.length}
        </button>
      ) : null}
    </Flex>
  );
}
