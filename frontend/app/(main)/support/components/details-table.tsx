'use client';

import { useState, type CSSProperties } from 'react';
import { useTranslation } from 'react-i18next';
import { Checkbox, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import type { RecentError } from '@/lib/support/recent-errors';
import type { SupportRow } from '../types';

const DETAILS_ID = 'support-sent-details';

const cell: CSSProperties = {
  padding: '8px 12px',
  fontSize: 'var(--font-size-2)',
  textAlign: 'left',
  verticalAlign: 'top',
};

/** The details sent with every request, shown before sending so nothing is shared silently. */
export function DetailsTable({
  summary,
  rows,
  recentErrors,
  includeErrors,
  onIncludeErrorsChange,
  describeError,
}: {
  /** One sentence naming what is sent; the rows open from it. */
  summary: string;
  rows: SupportRow[];
  recentErrors: RecentError[];
  includeErrors: boolean;
  onIncludeErrorsChange: (include: boolean) => void;
  describeError: (error: RecentError) => string;
}) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const rowBorder = (index: number): CSSProperties =>
    index > 0 ? { borderTop: '1px solid var(--border-subtle)' } : {};

  return (
    <Flex direction="column" gap="3">
      <Flex align="start" gap="2" wrap="wrap">
        <MaterialIcon name="verified_user" size={16} color="var(--accent-11)" style={{ marginTop: 2 }} />
        <Text as="p" size="2" style={{ margin: 0, flex: 1, minWidth: 0, color: 'var(--text-secondary)' }}>
          {summary}
        </Text>
        <Button
          intent="link"
          size="sm"
          type="button"
          aria-expanded={expanded}
          aria-controls={DETAILS_ID}
          onClick={() => setExpanded((value) => !value)}
          style={{ marginTop: -4 }}
        >
          {expanded ? t('support.details.hideDetails') : t('support.details.viewDetails')}
        </Button>
      </Flex>
      <Fold open={expanded}>
        <Card id={DETAILS_ID} padding="none" surface="subtle">
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <tbody>
              {rows.map((row, index) => (
                <tr key={row.label}>
                  <th
                    scope="row"
                    style={{ ...cell, ...rowBorder(index), width: '34%', fontWeight: 500, color: 'var(--text-secondary)' }}
                  >
                    {row.label}
                  </th>
                  <td style={{ ...cell, ...rowBorder(index), color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
                    {row.value}
                  </td>
                </tr>
              ))}
              {recentErrors.length > 0 && (
                <tr>
                  <th
                    scope="row"
                    style={{ ...cell, ...rowBorder(rows.length), width: '34%', fontWeight: 500, color: 'var(--text-secondary)' }}
                  >
                    {t('support.details.rows.recentErrors')}
                  </th>
                  <td style={{ ...cell, ...rowBorder(rows.length), color: 'var(--text-primary)' }}>
                    <Flex asChild align="center" gap="2">
                      <label>
                        <Checkbox
                          size="1"
                          checked={includeErrors}
                          onCheckedChange={(next) => onIncludeErrorsChange(next === true)}
                        />
                        <Text size="1">{t('support.details.includeErrors', { count: recentErrors.length })}</Text>
                      </label>
                    </Flex>
                    {includeErrors && (
                      <ul style={{ margin: '6px 0 0', paddingLeft: 16, display: 'grid', gap: 2 }}>
                        {recentErrors.map((error) => (
                          <li key={`${error.at}-${error.path}`} style={{ color: 'var(--text-secondary)' }}>
                            <Text size="1">{describeError(error)}</Text>{' '}
                            {error.requestId && (
                              <Text size="1" style={{ fontFamily: 'var(--code-font-family)', color: 'var(--text-secondary)' }}>
                                {error.requestId}
                              </Text>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </Card>
      </Fold>
    </Flex>
  );
}
