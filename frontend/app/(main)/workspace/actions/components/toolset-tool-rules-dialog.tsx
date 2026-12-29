'use client';

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Text } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { ToolsetsApi } from '@/app/(main)/toolsets/api';
import {
  McpToolRulesList,
  useToolRulesEditor,
  type ToolRulesApi,
} from '@/app/(main)/workspace/mcp-servers/components/mcp-tool-rules-editor';
import type { McpRuleTool } from '@/app/(main)/workspace/mcp-servers/tool-rules';
import { ruleToolsFromSchema } from '../utils/tool-names-from-schema';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';

/** A toolset instance's rules: an org action's are set by an admin, a personal one's by its owner. */
const TOOLSET_RULES_API: ToolRulesApi = {
  get: (instanceId) => ToolsetsApi.getToolRules(instanceId),
  save: (instanceId, rules) => ToolsetsApi.updateToolRules(instanceId, rules),
};

interface ToolsetToolRulesDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  instanceId: string;
  instanceName: string;
  toolsetType: string;
  /** The caller's own action, whose rules are theirs alone. */
  personal?: boolean;
  /** Portal host, to stack above a workspace drawer (`useWorkspaceDrawerNestedModalHost`). */
  container?: HTMLElement | null;
}

/** What happens when an assistant or agent wants to use one of a toolset's tools: Pre-approved,
 * Allow on approval or Deny. An admin changes an org action's, the owner a personal one's; everyone else sees them. */
export function ToolsetToolRulesDialog({
  open,
  onOpenChange,
  instanceId,
  instanceName,
  toolsetType,
  personal = false,
  container,
}: ToolsetToolRulesDialogProps) {
  const { t } = useTranslation();
  const [tools, setTools] = useState<McpRuleTool[] | null>(null);
  // The caught error, worded at render: `t` in the load's deps would load again on a language switch.
  // Boxed, as a caught value can itself be falsy.
  const [toolsFailure, setToolsFailure] = useState<{ error: unknown } | null>(null);

  useEffect(() => {
    if (!open || !toolsetType) return;
    let cancelled = false;
    setTools(null);
    setToolsFailure(null);
    ToolsetsApi.getToolsetRegistrySchema(toolsetType)
      .then((raw) => {
        if (!cancelled) setTools(ruleToolsFromSchema(raw));
      })
      .catch((err: unknown) => {
        if (!cancelled) setToolsFailure({ error: err });
      });
    return () => {
      cancelled = true;
    };
  }, [open, toolsetType]);

  const editor = useToolRulesEditor(instanceId, tools ?? [], open, {
    api: TOOLSET_RULES_API,
    listedOnly: true,
    source: 'toolset',
  });
  const ready = tools !== null && !editor.loading && !editor.loadError;
  const editable = ready && editor.canEdit;

  const save = async () => {
    if (await editor.save()) onOpenChange(false);
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      busy={editor.saving}
      container={container ?? undefined}
      width="lg"
      title={t('workspace.actions.toolRules.title', { name: instanceName })}
      description={
        <>
          {t(personal ? 'workspace.mcpServers.toolRules.description.personal' : 'workspace.actions.toolRules.description')}
          {ready && !editor.canEdit && <> <span>{t('workspace.actions.toolRules.readOnly')}</span></>}
        </>
      }
      footer={
        editable ? (
          <>
            <Button intent="secondary" type="button" disabled={editor.saving} onClick={() => onOpenChange(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              disabled={editor.changes === 0}
              loading={editor.saving}
              loadingLabel={t('common.saving')}
              onClick={() => void save()}
            >
              {t('common.save')}
            </Button>
          </>
        ) : (
          <Button intent="secondary" type="button" onClick={() => onOpenChange(false)}>
            {t('common.close')}
          </Button>
        )
      }
    >
      {toolsFailure ? (
        <Notice tone="danger" role="alert">
          {loadFailureText(t('workspace.actions.toolRules.toolsError'), toolsFailure.error)}
        </Notice>
      ) : tools === null ? (
        <ListSkeleton variant="two-line" count={4} statusLabel={t('workspace.mcpServers.toolRules.loading')} />
      ) : tools.length === 0 ? (
        <Text as="p" size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('workspace.mcpServers.toolRules.noTools')}
        </Text>
      ) : (
        <McpToolRulesList editor={editor} maxListHeight="55vh" />
      )}
    </AppDialog>
  );
}
