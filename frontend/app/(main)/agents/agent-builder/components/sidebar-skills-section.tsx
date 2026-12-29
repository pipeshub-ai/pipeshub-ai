'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Text } from '@radix-ui/themes';
import { CapabilityBadge, skillInstallationId, type Grantable } from './capability-badge';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { SkillForBuilder } from '../../types';
import type { NodeTemplate } from '../types';
import { prepareDragData } from '../sidebar-utils';
import { DraggableRow } from './sidebar-draggable-row';
import { AgentBuilderPaletteSkeletonList } from './agent-builder-palette-skeleton';

const rowLabelStyle: React.CSSProperties = {
  flex: 1,
  minWidth: 0,
  fontSize: 'var(--font-size-2)',
  lineHeight: '20px',
  color: 'var(--text-primary)',
  whiteSpace: 'normal',
  overflowWrap: 'anywhere',
  wordBreak: 'break-word',
  textAlign: 'left',
};

/** One skill: the same row as every other palette item, so its hover, height and "+" match theirs. */
function SkillPaletteRow(props: {
  template: NodeTemplate;
  isBuiltin: boolean;
  structureLocked: boolean;
  onPaletteStructureDragBlocked?: () => void;
}) {
  const { template, isBuiltin, structureLocked, onPaletteStructureDragBlocked } = props;
  return (
    <DraggableRow
      comfortable
      data={prepareDragData(template)}
      disabled={structureLocked}
      onBlocked={structureLocked ? onPaletteStructureDragBlocked : undefined}
    >
      <MaterialIcon name={isBuiltin ? 'verified' : 'psychology'} size={18} color="var(--text-secondary)" style={{ flexShrink: 0 }} />
      <span style={rowLabelStyle}>{template.label}</span>
    </DraggableRow>
  );
}

/**
 * Flat draggable list of `skill-*` node templates (no per-skill nesting,
 * unlike Tools/MCP which group by app/server) — matches the plan's "flat
 * draggable list" call for the Skills palette section.
 */
export function AgentBuilderSkillsSection(props: {
  availableSkills: SkillForBuilder[];
  skillTemplates: NodeTemplate[];
  loading: boolean;
  structureLocked?: boolean;
  onPaletteStructureDragBlocked?: () => void;
  /** What a run of this (saved) agent could use, by installation id; null: no badges. */
  grantable?: Grantable | null;
}) {
  const {
    availableSkills,
    skillTemplates,
    loading,
    structureLocked = false,
    onPaletteStructureDragBlocked,
    grantable = null,
  } = props;
  const { t } = useTranslation();

  if (loading) {
    return (
      <Box className="agent-builder-palette-nest">
        <AgentBuilderPaletteSkeletonList count={3} />
      </Box>
    );
  }

  if (skillTemplates.length === 0) {
    return (
      <Box className="agent-builder-palette-nest">
        <Text size="1" style={{ color: 'var(--text-secondary)', padding: 'var(--space-1) var(--space-2)' }}>
          {t('agentBuilder.noSkillsAvailable')}
        </Text>
      </Box>
    );
  }

  const isBuiltinByName = new Map(availableSkills.map((s) => [s.name, s.isBuiltin]));

  return (
    <Box className="agent-builder-palette-nest">
      {skillTemplates.map((template) => {
        const skillName = String(template.defaultConfig?.skillName ?? '');
        return (
          <React.Fragment key={template.type}>
            <SkillPaletteRow
              template={template}
              isBuiltin={isBuiltinByName.get(skillName) ?? false}
              structureLocked={structureLocked}
              onPaletteStructureDragBlocked={onPaletteStructureDragBlocked}
            />
            {grantable !== null && skillName !== '' ? (
              <CapabilityBadge item={grantable.get(skillInstallationId(skillName))} />
            ) : null}
          </React.Fragment>
        );
      })}
    </Box>
  );
}
