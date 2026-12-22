'use client';

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Flex, IconButton, Switch, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { CONTENT_FLAGGED, type SkillMetadata, type SkillTrustStanding } from '../types';
import { canToggleSkillAvailability } from '../skill-availability';
import { skillReviewNoticeKey } from '@/config';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { touchTarget } from '@/app/components/ui/responsive';

// ========================================
// Status -> badge color
// ========================================

const STATUS_COLOR: Record<string, 'green' | 'gray' | 'amber'> = {
  active: 'green',
  deprecated: 'gray',
  candidate: 'amber',
  disabled: 'gray',
};

const SOURCE_ICON: Record<string, string> = {
  builtin: 'verified',
  manual: 'edit_note',
  imported: 'download',
  learned: 'auto_awesome',
};

// ========================================
// Props
// ========================================

interface SkillCardProps {
  skill: SkillMetadata;
  onManage: () => void;
  /** Omitted for deprecated/candidate skills, and for builtins unless the
   *  caller is an org admin — see `canToggleSkillAvailability`. */
  onToggleAvailability?: (skill: SkillMetadata, nextEnabled: boolean) => void;
  /** Opens the sharing panel; shown on the caller's own custom skills only. */
  onShare?: (skill: SkillMetadata) => void;
}

/** A skill someone shared with the caller: as an editor or a viewer. */
export const isSharedWithMe = (skill: Pick<SkillMetadata, 'role'>): boolean =>
  skill.role === 'editor' || skill.role === 'viewer';

// ========================================
// SkillCard
// ========================================

export function SkillCard({ skill, onManage, onToggleAvailability, onShare }: SkillCardProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const [isHovered, setIsHovered] = useState(false);
  const [toggling, setToggling] = useState(false);
  const isBuiltin = skill.source === 'builtin';
  const isDisabled = skill.status === 'disabled';
  const canToggleAvailability =
    canToggleSkillAvailability(skill, isAdmin) && !!onToggleAvailability;
  const sharedWithMe = isSharedWithMe(skill);
  const canShare = !!onShare && !isBuiltin && !sharedWithMe;

  return (
    <Flex
      direction="column"
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        width: '100%',
        backgroundColor: isHovered ? 'var(--olive-3)' : 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: 'var(--space-3)',
        gap: 'var(--space-6)',
        cursor: 'pointer',
        opacity: isDisabled ? 0.72 : 1,
        transition: 'background-color 150ms ease, opacity 150ms ease',
      }}
    >
      <Flex direction="column" gap="3" style={{ width: '100%', flex: 1 }}>
        <Flex align="center" justify="between" style={{ width: '100%' }}>
          <Flex
            align="center"
            justify="center"
            style={{
              width: 'var(--space-8)',
              height: 'var(--space-8)',
              padding: 'var(--space-2)',
              backgroundColor: 'var(--gray-a2)',
              borderRadius: 'var(--radius-1)',
              flexShrink: 0,
            }}
          >
            <MaterialIcon name={SOURCE_ICON[skill.source] ?? 'psychology'} size={16} color="var(--gray-11)" />
          </Flex>
          <Flex align="center" gap="2">
            {canShare && (
              <IconButton
                size="1"
                variant="ghost"
                color="gray"
                aria-label={t('workspace.skills.sharing.share')}
                title={t('workspace.skills.sharing.share')}
                data-testid="skill-share-button"
                onClick={(e) => {
                  e.stopPropagation();
                  onShare(skill);
                }}
              >
                <MaterialIcon name="share" size={16} color="var(--gray-11)" />
              </IconButton>
            )}
            {canToggleAvailability && (
              // A visible caption, not just the screen-reader name; the label row is the tap area on phones.
              <Text
                as="label"
                size="1"
                onClick={(e) => e.stopPropagation()}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 'var(--space-2)',
                  color: 'var(--gray-11)',
                  cursor: toggling ? 'default' : 'pointer',
                  ...touchTarget(isMobile),
                }}
              >
                {t('workspace.skills.availability.short')}
                <Switch
                  checked={!isDisabled}
                  disabled={toggling}
                  size="1"
                  aria-label={t('workspace.skills.availability.label')}
                  style={{ cursor: toggling ? 'default' : 'pointer' }}
                  onCheckedChange={async (nextEnabled) => {
                    if (toggling) return;
                    setToggling(true);
                    try {
                      await onToggleAvailability?.(skill, nextEnabled);
                    } finally {
                      setToggling(false);
                    }
                  }}
                />
              </Text>
            )}
            {skill.status !== 'active' && (
              <Badge color={STATUS_COLOR[skill.status] ?? 'gray'} size="1">
                {t(`workspace.skills.status.${skill.status}`)}
              </Badge>
            )}
          </Flex>
        </Flex>

        <Flex direction="column" gap="1" style={{ width: '100%' }}>
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {skill.name}
          </Text>
          <Text
            size="1"
            style={{
              color: 'var(--gray-11)',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              display: '-webkit-box',
              WebkitLineClamp: 2,
              WebkitBoxOrient: 'vertical',
              minHeight: 32,
            }}
          >
            {skill.description}
          </Text>
          {skill.review && skill.review.state !== 'trusted' && <ReviewNotice standing={skill.review} />}
          {sharedWithMe && (
            <Flex align="center" gap="1" data-testid="skill-shared-badge" style={{ marginTop: 4 }}>
              <MaterialIcon name="group" size={14} color="var(--gray-11)" />
              <Text size="1" style={{ color: 'var(--gray-11)' }}>
                {t('workspace.skills.sharing.sharedBy', {
                  author: skill.author || t('workspace.skills.sharing.formerMember'),
                  role: t(skill.role === 'editor' ? 'workspace.skills.sharing.editor' : 'workspace.skills.sharing.viewer'),
                })}
              </Text>
            </Flex>
          )}
          <Flex align="center" gap="2" style={{ marginTop: 4 }}>
            <Text size="1" style={{ color: 'var(--gray-11)' }}>v{skill.version}</Text>
            {skill.category && (
              <Text size="1" style={{ color: 'var(--gray-11)' }}>· {skill.category}</Text>
            )}
          </Flex>
        </Flex>
      </Flex>

      <ManageButton onClick={onManage} readOnly={isBuiltin || skill.role === 'viewer'} />
    </Flex>
  );
}

// ========================================
// Sub-components
// ========================================

/** Why agents cannot use an imported skill's current content (ADR-SEC-01), in the reader's language. */
function ReviewNotice({ standing }: { standing: SkillTrustStanding }) {
  const { t } = useTranslation();
  const flagged = standing.reasonCode === CONTENT_FLAGGED;
  return (
    <Flex align="start" gap="1" data-testid="skill-review-notice" style={{ marginTop: 4 }}>
      <MaterialIcon name={standing.state === 'denied' ? 'block' : flagged ? 'warning' : 'hourglass_top'} size={14} color="var(--amber-11)" />
      <Text size="1" style={{ color: 'var(--amber-11)' }}>
        {t(skillReviewNoticeKey(standing) ?? (flagged ? 'workspace.skills.scan.flagged' : 'workspace.skills.scan.notUsable'))}
      </Text>
    </Flex>
  );
}

function ManageButton({ onClick, readOnly }: { onClick: () => void; readOnly: boolean }) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [isHovered, setIsHovered] = useState(false);

  return (
    <button
      type="button"
      onClick={(e) => {
        e.stopPropagation();
        onClick();
      }}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        appearance: 'none',
        margin: 0,
        font: 'inherit',
        outline: 'none',
        border: '1px solid var(--accent-a6)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        gap: 'var(--space-2)',
        width: '100%',
        height: isMobile ? 44 : 'var(--space-6)',
        borderRadius: 'var(--radius-2)',
        backgroundColor: isHovered ? 'var(--accent-a4)' : 'var(--accent-a3)',
        cursor: 'pointer',
        transition: 'background-color 150ms ease',
      }}
    >
      <MaterialIcon name={readOnly ? 'visibility' : 'settings'} size={16} color="var(--accent-11)" />
      <span style={{ fontSize: 14, fontWeight: 500, lineHeight: '20px', color: 'var(--accent-11)' }}>
        {readOnly ? t('workspace.skills.cta.view') : t('workspace.skills.cta.manage')}
      </span>
    </button>
  );
}
