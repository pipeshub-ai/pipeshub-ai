'use client';

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Switch, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import type { Tone } from '@/app/components/ui/design-config';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { CatalogCard } from '@/app/(main)/workspace/components/catalog-card';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { CONTENT_FLAGGED, type SkillMetadata, type SkillTrustStanding } from '../types';
import { canToggleSkillAvailability } from '../skill-availability';
import { skillReviewNoticeKey } from '@/config';

const STATUS_TONE: Record<string, Tone> = {
  active: 'success',
  deprecated: 'neutral',
  candidate: 'warning',
  disabled: 'neutral',
};

const SOURCE_ICON: Record<string, string> = {
  builtin: 'verified',
  manual: 'edit_note',
  imported: 'download',
  learned: 'auto_awesome',
};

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

export function SkillCard({ skill, onManage, onToggleAvailability, onShare }: SkillCardProps) {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const [toggling, setToggling] = useState(false);
  const isBuiltin = skill.source === 'builtin';
  const isDisabled = skill.status === 'disabled';
  const canToggleAvailability =
    canToggleSkillAvailability(skill, isAdmin) && !!onToggleAvailability;
  const sharedWithMe = isSharedWithMe(skill);
  const canShare = !!onShare && !isBuiltin && !sharedWithMe;
  const readOnly = isBuiltin || skill.role === 'viewer';

  return (
    <CatalogCard
      logo={<MaterialIcon name={SOURCE_ICON[skill.source] ?? 'psychology'} size={18} />}
      title={skill.name}
      meta={[`v${skill.version}`, skill.category].filter(Boolean).join(' · ')}
      description={skill.description}
      onOpen={onManage}
      corner={
        <>
          {skill.status !== 'active' && (
            <Badge tone={STATUS_TONE[skill.status]}>{t(`workspace.skills.status.${skill.status}`)}</Badge>
          )}
          {canShare && (
            <IconButton
              icon="share"
              tooltip
              aria-label={t('workspace.skills.sharing.share')}
              data-testid="skill-share-button"
              onClick={(e) => {
                e.stopPropagation();
                onShare(skill);
              }}
            />
          )}
        </>
      }
      status={
        canToggleAvailability && (
          // A visible caption, not just the screen-reader name; the whole label is the tap area.
          <Text
            as="label"
            size="1"
            onClick={(e) => e.stopPropagation()}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 'var(--space-2)',
              color: 'var(--text-secondary)',
              cursor: toggling ? 'default' : 'pointer',
            }}
          >
            <Switch
              checked={!isDisabled}
              disabled={toggling}
              size="1"
              aria-label={t('workspace.skills.availability.label')}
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
            {t('workspace.skills.availability.short')}
          </Text>
        )
      }
      action={
        <Button
          type="button"
          intent="secondary"
          size="sm"
          icon={readOnly ? 'visibility' : 'settings'}
          onClick={(e) => {
            e.stopPropagation();
            onManage();
          }}
        >
          {readOnly ? t('workspace.skills.cta.view') : t('workspace.skills.cta.manage')}
        </Button>
      }
    >
      {skill.review && skill.review.state !== 'trusted' && <ReviewNotice standing={skill.review} />}
      {sharedWithMe && (
        <Flex align="center" gap="1" data-testid="skill-shared-badge">
          <MaterialIcon name="group" size={14} color="var(--text-secondary)" />
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('workspace.skills.sharing.sharedBy', {
              author: skill.author || t('workspace.skills.sharing.formerMember'),
              role: t(skill.role === 'editor' ? 'workspace.skills.sharing.editor' : 'workspace.skills.sharing.viewer'),
            })}
          </Text>
        </Flex>
      )}
    </CatalogCard>
  );
}

/** Why agents cannot use an imported skill's current content (ADR-SEC-01), in the reader's language. */
function ReviewNotice({ standing }: { standing: SkillTrustStanding }) {
  const { t } = useTranslation();
  const flagged = standing.reasonCode === CONTENT_FLAGGED;
  return (
    <Flex align="start" gap="1" data-testid="skill-review-notice">
      <MaterialIcon name={standing.state === 'denied' ? 'block' : flagged ? 'warning' : 'hourglass_top'} size={14} color="var(--amber-11)" style={{ marginTop: 1 }} />
      <Text size="1" style={{ color: 'var(--amber-11)' }}>
        {t(skillReviewNoticeKey(standing) ?? (flagged ? 'workspace.skills.scan.flagged' : 'workspace.skills.scan.notUsable'))}
      </Text>
    </Flex>
  );
}
