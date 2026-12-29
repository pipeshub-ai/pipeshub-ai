'use client';

import React, { useId, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Fold } from '@/app/components/ui/fold';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

const fieldsetStyle: React.CSSProperties = { margin: 0, minWidth: 0 };

/**
 * A titled group of settings (`<fieldset>` + `<legend>`). When `collapsible`, it
 * starts closed and its header shows `summary`; `forceOpen` keeps it open (e.g. a
 * field inside has an error).
 */
export function SettingsSection({
  title,
  description,
  collapsible = false,
  summary,
  forceOpen = false,
  children,
}: {
  title: string;
  description?: string;
  collapsible?: boolean;
  summary?: string;
  forceOpen?: boolean;
  children: React.ReactNode;
}) {
  const contentId = useId();
  const [open, setOpen] = useState(!collapsible);
  const expanded = !collapsible || open || forceOpen;

  const heading = (
    <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
      {title}
    </Text>
  );

  return (
    <fieldset className="card" data-padding="md" data-surface="subtle" style={fieldsetStyle}>
      <legend style={{ padding: 0, width: '100%', float: 'left' }}>
        {collapsible ? (
          <button
            type="button"
            aria-expanded={expanded}
            aria-controls={contentId}
            onClick={() => setOpen(!expanded)}
            className="title-link"
            style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', width: '100%' }}
          >
            <MaterialIcon name="chevron_right" size={20} color="var(--text-secondary)" className="disclosure-chevron" />
            <Flex direction="column" style={{ minWidth: 0 }}>
              {heading}
              {!expanded && summary ? (
                <Text size="1" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
                  {summary}
                </Text>
              ) : null}
            </Flex>
          </button>
        ) : (
          heading
        )}
      </legend>
      <div style={{ clear: 'both' }} />
      {description ? (
        <Text as="p" size="1" style={{ color: 'var(--text-secondary)', marginTop: 4 }}>
          {description}
        </Text>
      ) : null}
      <Fold id={contentId} open={expanded} keepMounted>
        <Flex direction="column" gap="4" pt="4">
          {children}
        </Flex>
      </Fold>
    </fieldset>
  );
}
