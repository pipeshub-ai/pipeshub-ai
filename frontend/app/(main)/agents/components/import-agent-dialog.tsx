'use client';

import React, { useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { isProcessedError } from '@/lib/api/api-error';
import { describeFailure } from '@/lib/api/error-description';
import { useMobileSidebarStore } from '@/lib/store/mobile-sidebar-store';
import {
  AGENT_CONFIG_MAX_BYTES,
  AgentConfigApi,
  modelDisplayName,
  readAgentExport,
  type ConfiguredModel,
  saveImportResult,
  type ImportPreview,
  type ReadExport,
} from '../config-transfer';

type Step =
  | { kind: 'choose'; refusal: string | null }
  | { kind: 'preview'; document: Record<string, unknown>; preview: ImportPreview; refusal: string | null };

/** The file's text; FileReader, so it reads the same in every browser the dashboard supports. */
const readText = (file: File): Promise<string> =>
  new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ''));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(file);
  });

/**
 * The server's own words on a refused import, whatever shape it answered in, when they were written for a
 * reader (with the reference an admin can find it by); else null. Only for an API failure: our own errors'
 * text is not for the person.
 */
function refusalMessage(error: unknown): string | null {
  return isProcessedError(error) ? describeFailure(error) || null : null;
}

/**
 * One label and its values: side by side from `sm`, stacked on a phone. The label's width is a width, not a
 * flex basis: in the stacked (column) direction a basis is a height, which opened a gap under every label.
 */
export function PreviewRow({ label, values }: { label: string; values: string[] }) {
  if (values.length === 0) return null;
  return (
    <Flex
      data-testid="import-preview-row"
      gap={{ initial: '1', sm: '3' }}
      direction={{ initial: 'column', sm: 'row' }}
      style={{ padding: 'var(--space-2) 0', borderBottom: '1px solid var(--border-default)' }}
    >
      <Text size="2" weight="medium" style={{ flexShrink: 0, minWidth: 96, color: 'var(--text-secondary)' }}>
        {label}
      </Text>
      <Text size="2" style={{ color: 'var(--text-primary)', minWidth: 0, overflowWrap: 'anywhere' }}>
        {values.join(', ')}
      </Text>
    </Flex>
  );
}

/**
 * "Import" beside "New agent" (C4.08): choose an `.agent.json` file, see
 * what it holds by name, and import it as a new agent of yours, shared with
 * no one. The builder then opens with what still needs choosing pinned at top.
 */
export function ImportAgentDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const { t } = useTranslation();
  const router = useRouter();
  const input = useRef<HTMLInputElement>(null);
  const [step, setStep] = useState<Step>({ kind: 'choose', refusal: null });
  const [dragging, setDragging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [configured, setConfigured] = useState<ConfiguredModel[]>([]);

  useEffect(() => {
    if (open) setStep({ kind: 'choose', refusal: null });
  }, [open]);

  const previewing = step.kind === 'preview';
  useEffect(() => {
    if (!previewing) return;
    let live = true;
    void AgentConfigApi.configuredModels().then((models) => {
      if (live) setConfigured(models);
    });
    return () => {
      live = false;
    };
  }, [previewing]);

  const problemText = (read: Extract<ReadExport, { ok: false }>): string => {
    if (read.problem === 'newerSchema' && read.schemaVersion !== undefined) {
      return t('agentTransfer.import.newerSchema', { version: read.schemaVersion });
    }
    return read.problem === 'tooBig' ? t('agentTransfer.import.tooBig') : t('agentTransfer.import.notExport');
  };

  const choose = async (file: File | undefined) => {
    if (!file) return;
    if (file.size > AGENT_CONFIG_MAX_BYTES) {
      setStep({ kind: 'choose', refusal: t('agentTransfer.import.tooBig') });
      return;
    }
    let read: ReadExport;
    try {
      read = readAgentExport(await readText(file));
    } catch {
      read = { ok: false, problem: 'notExport' };
    }
    if (read.ok === true) {
      setStep({ kind: 'preview', document: read.document, preview: read.preview, refusal: null });
    } else {
      setStep({ kind: 'choose', refusal: problemText(read as Extract<ReadExport, { ok: false }>) });
    }
  };

  const runImport = async () => {
    if (step.kind !== 'preview') return;
    setBusy(true);
    try {
      const result = await AgentConfigApi.importAgent(step.document);
      saveImportResult(result);
      onOpenChange(false);
      useMobileSidebarStore.getState().close();
      router.push(`/agents/edit?agentKey=${encodeURIComponent(result.agentKey)}&imported=1`);
    } catch (error) {
      setStep({ ...step, refusal: refusalMessage(error) ?? t('agentTransfer.import.failed') });
    } finally {
      setBusy(false);
    }
  };

  const preview = step.kind === 'preview' ? step.preview : null;
  const limits = preview
    ? [
        ...(preview.maxTurns !== null ? [t('agentTransfer.import.turns', { count: preview.maxTurns })] : []),
        ...(preview.maxCostUsd !== null ? [t('agentTransfer.import.costPerRun', { cost: `$${String(preview.maxCostUsd)}` })] : []),
      ]
    : [];
  const safety = preview?.gates
    ? [
        ...(preview.gates.planApproval ? [t('agentBuilder.gates.planApproval')] : []),
        ...preview.gates.checks.map((kind) => t(`agentBuilder.gates.kind.${kind}`)),
      ]
    : [];

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      busy={busy}
      title={preview ? t('agentTransfer.import.previewTitle', { name: preview.name }) : t('agentTransfer.import.title')}
      description={
        preview
          ? preview.sourceVersion !== null
            ? t('agentTransfer.import.fromVersion', { version: preview.sourceVersion })
            : t('agentTransfer.import.fromDraft')
          : t('agentTransfer.import.choose')
      }
      footer={
        <>
          {step.kind === 'preview' ? (
            <Button intent="secondary" type="button" disabled={busy} onClick={() => setStep({ kind: 'choose', refusal: null })}>
              {t('agentTransfer.import.back')}
            </Button>
          ) : (
            <Button intent="secondary" type="button" onClick={() => onOpenChange(false)}>
              {t('agentTransfer.import.cancel')}
            </Button>
          )}
          <Button
            type="button"
            disabled={step.kind !== 'preview'}
            loading={busy}
            loadingLabel={t('agentTransfer.import.importing')}
            onClick={() => void runImport()}
          >
            {t('agentTransfer.import.import')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="3">
        {step.refusal ? (
          <Notice tone="danger" role="alert" title={t('agentTransfer.import.refusedTitle')}>
            {step.refusal}
          </Notice>
        ) : null}

        {step.kind === 'choose' ? (
          <Flex
            direction="column"
            align="center"
            justify="center"
            gap="2"
            className="eased hover-fill"
            role="button"
            tabIndex={0}
            aria-label={t('agentTransfer.import.dropAria')}
            onClick={() => input.current?.click()}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') input.current?.click();
            }}
            onDragOver={(e) => {
              e.preventDefault();
              setDragging(true);
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragging(false);
              void choose(e.dataTransfer.files?.[0]);
            }}
            style={{
              border: `1px dashed ${dragging ? 'var(--accent-9)' : 'var(--border-strong)'}`,
              borderRadius: 'var(--radius-3)',
              ...(dragging ? { background: 'var(--accent-2)' } : {}),
              padding: 'var(--space-5) var(--space-4)',
              textAlign: 'center',
              cursor: 'pointer',
              minHeight: 'calc(var(--space-9) * 2)',
            }}
          >
            <IconTile icon="upload_file" size="lg" />
            <Text size="2" style={{ color: 'var(--text-secondary)' }}>
              {t('agentTransfer.import.drop')}
            </Text>
            <input
              ref={input}
              type="file"
              accept=".json,application/json"
              aria-label={t('agentTransfer.import.fileAria')}
              style={{ display: 'none' }}
              onChange={(e) => {
                void choose(e.target.files?.[0]);
                e.target.value = '';
              }}
            />
          </Flex>
        ) : (
          <Flex direction="column" className="enter-fade">
            <PreviewRow
              label={t('agentTransfer.import.models')}
              values={step.preview.models.map((model) => modelDisplayName(model, configured))}
            />
            <PreviewRow label={t('agentTransfer.import.actions')} values={[...step.preview.actions, ...step.preview.mcpServers]} />
            <PreviewRow label={t('agentTransfer.import.knowledge')} values={step.preview.knowledge} />
            <PreviewRow label={t('agentTransfer.import.skills')} values={step.preview.skills} />
            <PreviewRow label={t('agentTransfer.import.limits')} values={limits} />
            <PreviewRow label={t('agentBuilder.gates.title')} values={safety} />
            <Text size="1" style={{ color: 'var(--text-secondary)', marginTop: 'var(--space-3)' }}>
              {t('agentTransfer.import.newAgentNote')}
            </Text>
          </Flex>
        )}
      </Flex>
    </AppDialog>
  );
}
