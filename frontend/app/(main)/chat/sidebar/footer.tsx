'use client';

import { useState, useRef, useMemo, useEffect } from 'react';
import { Flex, Box, Text, Button, VisuallyHidden } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { UserAvatar } from '@/app/components/ui/user-avatar';
import { HEADER_ELEMENT_SIZE, ICON_SIZE_DEFAULT } from '@/app/components/sidebar';
import { SIDEBAR_FOCUS_CLASS } from '@/app/components/sidebar/sidebar-focus-style';
import { WorkspaceMenu } from '@/config';
import type { OrgInfo } from '@/app/components/workspace-menu';
import { useOrg, useOrgLogo } from '@/app/(main)/workspace/general/use-org';
import { SetupList } from '@/app/(main)/components/setup-list/setup-list';
import { GettingStartedCard } from '@/app/(main)/components/getting-started/getting-started-card';

/**
 * Sidebar footer — organisation selector button + popup menu.
 *
 * Reads the org and its logo from the session cache (fetched once, refreshed
 * by the General settings writes).
 */
export function ChatSidebarFooter() {
  const [isMenuOpen, setIsMenuOpen] = useState(false);
  const triggerRef = useRef<HTMLDivElement>(null);
  const { t } = useTranslation();
  const { data: orgData } = useOrg();
  const { data: logoData } = useOrgLogo();
  const orgLogoUrl = logoData ?? null;

  const org = useMemo<OrgInfo | null>(
    () =>
      orgData
        ? {
            _id: orgData._id,
            registeredName: orgData.registeredName,
            shortName: orgData.shortName,
            domain: orgData.domain,
            accountType: orgData.accountType,
            logoUrl: orgLogoUrl,
          }
        : null,
    [orgData, orgLogoUrl],
  );

  const orgName = org?.shortName || org?.registeredName;
  // The button is named by its content, so what is drawn on it is always part of its name (WCAG 2.5.3 Label in Name). An aria-label would be
  // compared with the drawn text by axe's label-content-name-mismatch, which reads the avatar's initials and the name run together
  // ("E2E2E") whether or not they are aria-hidden. The initials only repeat the name, so the avatar is hidden from the name; the words that
  // say what the button is follow the name, visually hidden.
  const triggerWords = t('workspaceMenu.triggerLabelNoName');

  return (
    <>
    <SetupList />
    <GettingStartedCard />
    <Box style={{ padding: 'var(--space-2)', position: 'relative' }}>
      <WorkspaceMenu
        isOpen={isMenuOpen}
        onOpen={() => setIsMenuOpen(true)}
        onClose={() => setIsMenuOpen(false)}
        org={org}
        trigger={
          // A real button, so the menu opens from the keyboard and focus comes back to it.
          <Button
            type="button"
            variant="soft"
            color="gray"
            size="3"
            className={`${SIDEBAR_FOCUS_CLASS} touch-size`}
            style={{
              width: '100%',
              justifyContent: 'flex-start',
              gap: 'var(--space-2)',
              // The 32px avatar sits 4px from the 40px button's edge on every side.
              paddingLeft: 'var(--space-1)',
              paddingRight: 'var(--space-2)',
              borderRadius: 'var(--radius-1)',
              boxShadow: 'inset 0 0 0 1px var(--border-subtle)',
            }}
          >
            {/* Org avatar — logo if available, else initial */}
            <span aria-hidden="true" style={{ display: 'flex', flexShrink: 0 }}>
              <UserAvatar
                fullName={orgName}
                src={orgLogoUrl}
                size={HEADER_ELEMENT_SIZE}
                radius="small"
              />
            </span>

            {/* Org name */}
            <Text
              size="2"
              weight="medium"
              style={{
                flex: 1,
                minWidth: 0,
                textAlign: 'left',
                color: 'var(--text-primary)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {orgName}
            </Text>
            <VisuallyHidden> {triggerWords}</VisuallyHidden>

            <MaterialIcon
              name={isMenuOpen ? 'expand_less' : 'expand_more'}
              size={ICON_SIZE_DEFAULT}
              color="var(--text-secondary)"
              style={{ userSelect: 'none', flexShrink: 0 }}
            />
          </Button>
        }
      />
    </Box>
    </>
  );
}
