'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Link, Text, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { PersonMark } from '@/app/components/ui/person-mark';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import type { RecordPerson, SearchResultMetadata } from '@/chat/types';

const DAY_MS = 86_400_000;

/**
 * A source date for a card: relative inside 31 days ("3 days ago"), else `d MMM yyyy` in the reader's locale. A
 * future date is written out, never as "in 2 days". Null when there is no date.
 */
export function formatSourceDate(ms: number | null | undefined, locale: string, now: number = Date.now()): string | null {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return null;
  const days = Math.floor((now - ms) / DAY_MS);
  if (days >= 0 && days < 31) {
    return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(-days, 'day');
  }
  return new Intl.DateTimeFormat(locale, { day: 'numeric', month: 'short', year: 'numeric' }).format(ms);
}

/** How long ago the record last synced, in words ("3 hours ago"); null without a valid time. */
export function formatSyncAge(iso: string | undefined, locale: string, now: number = Date.now()): string | null {
  if (!iso) return null;
  const at = new Date(iso).getTime();
  if (!Number.isFinite(at)) return null;
  const seconds = Math.max(0, Math.round((now - at) / 1000));
  const rtf = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' });
  if (seconds < 60) return rtf.format(0, 'second');
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return rtf.format(-minutes, 'minute');
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return rtf.format(-hours, 'hour');
  const days = Math.floor(hours / 24);
  if (days < 30) return rtf.format(-days, 'day');
  const months = Math.floor(days / 30);
  if (months < 12) return rtf.format(-months, 'month');
  return rtf.format(-Math.floor(months / 12), 'year');
}

function PersonButton({
  person,
  label,
  onPick,
}: {
  person: RecordPerson;
  /** What the button does, with the person's name: its tooltip and accessible name. */
  label: string;
  onPick?: (person: RecordPerson) => void;
}) {
  const isMobile = useIsMobile();
  const name = (
    <Text size="1" weight="medium" style={{ color: 'var(--text-primary)' }}>
      {person.name}
    </Text>
  );
  // The mark sits beside the button, not in it: a control's visible text must be inside its accessible name
  // (WCAG 2.5.3), and the initials are not.
  return (
    <Flex align="center" gap="1" asChild>
      <span>
        <PersonMark name={person.name} size={16} />
        {onPick ? (
          <Tooltip content={label}>
            {/* A Radix link button, as elsewhere in the product: it brings the theme's keyboard focus ring. */}
            <Link asChild size="1" weight="medium" color="gray" highContrast underline="hover">
              <button
                type="button"
                aria-label={label}
                data-person-filter=""
                onClick={() => onPick(person)}
                style={{
                  background: 'none',
                  border: 0,
                  padding: 0,
                  cursor: 'pointer',
                  display: 'inline-flex',
                  alignItems: 'center',
                  minHeight: isMobile ? 44 : undefined,
                }}
              >
                {person.name}
              </button>
            </Link>
          </Tooltip>
        ) : (
          name
        )}
      </span>
    </Flex>
  );
}

const sameName = (a: string, b: string) => a.trim().toLocaleLowerCase() === b.trim().toLocaleLowerCase();

/**
 * The folders under the source. A location starts at the record's app, which the card already names as its source,
 * so that first segment is left out when it is the source's own name.
 */
export function placeTrail(location: ProvenanceFields['location'], sourceLabel: string): string[] {
  const trail = (location ?? []).filter((s): s is string => typeof s === 'string' && s.trim() !== '');
  return trail.length > 0 && sameName(trail[0], sourceLabel) ? trail.slice(1) : trail;
}

export type ProvenanceFields = Pick<
  SearchResultMetadata,
  'location' | 'sourceCreatedAtTimestamp' | 'sourceLastModifiedTimestamp' | 'author' | 'lastModifiedBy' | 'updatedAt'
>;

interface RecordProvenanceProps {
  metadata: ProvenanceFields;
  /** The source as the card names it ("SharePoint", or the instance's name). */
  sourceLabel: string;
  onPickAuthor?: (person: RecordPerson) => void;
  onPickModifier?: (person: RecordPerson) => void;
}

/**
 * Where a record lives and who made it, as the source reports it. A fact the source does not give is left out; the
 * sync time is never shown as the modified date and appears only in a tooltip.
 */
export function RecordProvenance({ metadata, sourceLabel, onPickAuthor, onPickModifier }: RecordProvenanceProps) {
  const { t, i18n } = useTranslation();
  const locale = i18n?.language || 'en-US';
  const trail = placeTrail(metadata.location, sourceLabel);
  const created = formatSourceDate(metadata.sourceCreatedAtTimestamp, locale);
  const modified = formatSourceDate(metadata.sourceLastModifiedTimestamp, locale);
  const modifiedFull =
    modified !== null
      ? new Intl.DateTimeFormat(locale, { day: 'numeric', month: 'long', year: 'numeric' }).format(
          metadata.sourceLastModifiedTimestamp as number,
        )
      : null;
  const syncAge = formatSyncAge(metadata.updatedAt, locale);
  const syncedTip = syncAge ? t('search.provenance.syncedTip', { age: syncAge }) : null;
  const fullTrail = [sourceLabel, ...trail].join(' › ');
  // With no modified date the sync time has no date to sit under, so it joins the place's tooltip.
  const placeTip = modified === null && syncedTip ? `${fullTrail}. ${syncedTip}` : fullTrail;
  const author = metadata.author?.id && metadata.author.name ? metadata.author : null;
  const modifier = metadata.lastModifiedBy?.id && metadata.lastModifiedBy.name ? metadata.lastModifiedBy : null;
  const muted = { color: 'var(--text-secondary)' } as const;
  const sep = (
    <Text size="1" aria-hidden="true" style={muted}>
      ·
    </Text>
  );
  const facts: React.ReactNode[] = [];
  if (author) {
    facts.push(
      <Flex key="author" align="center" gap="1">
        <Text size="1" style={muted}>
          {t('search.provenance.author')}
        </Text>
        <PersonButton
          person={author}
          label={t('search.provenance.filterByAuthor', { name: author.name })}
          onPick={onPickAuthor}
        />
      </Flex>,
    );
  }
  if (created) {
    facts.push(
      <Text key="created" size="1" style={muted}>
        {t('search.provenance.created', { date: created })}
      </Text>,
    );
  }
  if (modified) {
    facts.push(
      <Flex key="modified" align="center" gap="1" wrap="wrap">
        <Tooltip
          content={
            syncAge
              ? t('search.provenance.modifiedTip', { source: sourceLabel, date: modifiedFull, age: syncAge })
              : t('search.provenance.modifiedTipNoSync', { source: sourceLabel, date: modifiedFull })
          }
        >
          <Text
            size="1"
            tabIndex={0}
            data-provenance-modified=""
            style={{ ...muted, textDecoration: 'underline dotted', textUnderlineOffset: 'var(--space-1)' }}
          >
            {t('search.provenance.modified', { date: modified })}
          </Text>
        </Tooltip>
        {modifier && (
          <>
            <Text size="1" style={muted}>
              {t('search.provenance.by')}
            </Text>
            <PersonButton
              person={modifier}
              label={t('search.provenance.filterByModifier', { name: modifier.name })}
              onPick={onPickModifier}
            />
          </>
        )}
      </Flex>,
    );
  } else if (modifier) {
    facts.push(
      <Flex key="modifier" align="center" gap="1">
        <Text size="1" style={muted}>
          {t('search.provenance.lastModifiedBy')}
        </Text>
        <PersonButton
          person={modifier}
          label={t('search.provenance.filterByModifier', { name: modifier.name })}
          onPick={onPickModifier}
        />
      </Flex>,
    );
  }

  return (
    <Flex direction="column" gap="1" style={{ minWidth: 0 }} data-record-provenance="">
      <Tooltip content={placeTip}>
        <Flex
          align="center"
          gap="1"
          tabIndex={0}
          aria-label={placeTip}
          data-provenance-place=""
          style={{ minWidth: 0, maxWidth: '100%', overflow: 'hidden' }}
        >
          {/* Both ends shrink: a long source name stops at half the line so the trail keeps the rest. */}
          <Text
            size="1"
            weight="medium"
            truncate
            style={{ ...muted, minWidth: 0, flex: '0 1 auto', maxWidth: trail.length > 0 ? '50%' : undefined }}
          >
            {sourceLabel}
          </Text>
          {trail.length > 0 && (
            <>
              <MaterialIcon name="chevron_right" size={14} color="var(--text-secondary)" style={{ flexShrink: 0 }} />
              <Text size="1" truncate style={{ ...muted, minWidth: 0, flex: '1 1 0' }}>
                {trail.join(' › ')}
              </Text>
            </>
          )}
        </Flex>
      </Tooltip>
      {facts.length > 0 && (
        <Flex align="center" gap="2" wrap="wrap" style={{ rowGap: 'var(--space-1)' }}>
          {facts.map((fact, i) => (
            <React.Fragment key={i}>
              {i > 0 && sep}
              {fact}
            </React.Fragment>
          ))}
        </Flex>
      )}
    </Flex>
  );
}
