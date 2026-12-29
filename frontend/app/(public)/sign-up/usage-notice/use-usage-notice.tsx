'use client';

import React, { useState } from 'react';
import { Checkbox, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { OrgExistsAnswer, SignUpNotice } from '../sign-up-notice';

const TELEMETRY_DOCS_URL = 'https://docs.pipeshub.com/security-and-privacy#telemetry';

/** The deployment says whether it records telemetry in the org-exists answer. */
type WithTelemetry = { telemetry?: boolean };

/**
 * The sign-up form's notice of what this deployment shares with PipesHub, with a "Don't email me"
 * choice. Shown when the deployment records telemetry; unknown is treated as recording (the
 * edition default), so the disclosure is never skipped.
 */
export function useUsageNotice(answer: OrgExistsAnswer, disabled: boolean): SignUpNotice {
  const { t } = useTranslation();
  const [contactOptOut, setContactOptOut] = useState(false);
  const shown = answer === null || (answer !== undefined && (answer as WithTelemetry).telemetry === true);
  if (!shown) return { node: null, contactOptOut: false };
  return {
    contactOptOut,
    node: (
      <Flex direction="column" gap="2">
        <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: '18px' }}>
          {t('auth.signUp.telemetryNotice')}
        </Text>
        <Flex align="center" gap="3" wrap="wrap">
          <Text as="label" size="1" style={{ color: 'var(--text-primary)', cursor: 'pointer' }}>
            <Flex align="center" gap="2">
              <Checkbox
                checked={contactOptOut}
                onCheckedChange={(c) => setContactOptOut(c === true)}
                disabled={disabled}
              />
              {t('auth.signUp.telemetryOptOut')}
            </Flex>
          </Text>
          <Text size="1">
            <a href={TELEMETRY_DOCS_URL} target="_blank" rel="noopener noreferrer">
              {t('auth.signUp.telemetryLearnMore')}
            </a>
          </Text>
        </Flex>
      </Flex>
    ),
  };
}
