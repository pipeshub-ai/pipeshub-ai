'use client';

import { asRecord } from '@/lib/utils/safe';
import { useCallback, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Tabs, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FormField, FormFieldTextField } from '../../../components';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { useSkillsStore } from '../store';
import { SkillsApi, skillRequestFailure } from '../api';
import { MAX_SKILL_NAME_LENGTH, SKILL_NAME_RE, type ImportPreview, type ImportSourceTab } from '../types';
import { SkillFindings } from './skill-findings';
import { formatSize } from '@/lib/utils/formatters';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';

function isValidSkillName(name: string): boolean {
  return SKILL_NAME_RE.test(name) && name.length <= MAX_SKILL_NAME_LENGTH;
}

export function SkillImportDialog() {
  const { t } = useTranslation();
  const { importDialogOpen, closeImportDialog, setSkills } = useSkillsStore();
  const [tab, setTab] = useState<ImportSourceTab>('npm');
  const [npmCommand, setNpmCommand] = useState('');
  const [url, setUrl] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [importName, setImportName] = useState('');
  const [previewing, setPreviewing] = useState(false);
  const [finalizing, setFinalizing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const reset = useCallback(() => {
    setNpmCommand('');
    setUrl('');
    setFile(null);
    setPreview(null);
    setImportName('');
    setError(null);
    setTab('npm');
  }, []);

  const handleClose = useCallback(() => {
    closeImportDialog();
    reset();
  }, [closeImportDialog, reset]);

  // A preview belongs to the source it was made from: a changed source must be previewed again before it is saved.
  const clearPreview = useCallback(() => {
    setPreview(null);
    setImportName('');
    setError(null);
  }, []);

  const handlePreview = useCallback(async () => {
    setError(null);
    setPreviewing(true);
    try {
      let result: ImportPreview;
      if (tab === 'npm') {
        if (!npmCommand.trim()) return;
        result = await SkillsApi.previewNpmImport(npmCommand.trim());
      } else if (tab === 'url') {
        if (!url.trim()) return;
        result = await SkillsApi.previewUrlImport(url.trim());
      } else {
        if (!file) return;
        result = await SkillsApi.previewUploadImport(file);
      }
      setPreview(result);
      setImportName(result.name);
    } catch (error) {
      // The dialog says why it was refused (an unsupported archive, a blocked package), not only that it was.
      setError(getUserFacingErrorMessage(error, t('workspace.skills.import.previewError')));
      setPreview(null);
      setImportName('');
    } finally {
      setPreviewing(false);
    }
  }, [tab, npmCommand, url, file, t]);

  const handleFinalize = useCallback(async () => {
    if (!preview || finalizing || !isValidSkillName(importName)) return;
    setFinalizing(true);
    try {
      // Saving repeats the preview request: the server fetches the source again and refuses it if it changed since.
      // Refused files are left out only because the button said so ("Import without these files").
      const save = {
        digest: preview.digest,
        name: importName,
        ...((preview.refused ?? []).length > 0 ? { acceptRefusals: true } : {}),
      };
      if (tab === 'npm') await SkillsApi.saveNpmImport(npmCommand.trim(), save);
      else if (tab === 'url') await SkillsApi.saveUrlImport(url.trim(), save);
      else if (file) await SkillsApi.saveUploadImport(file, save);
      else return;
      toast.success(t('workspace.skills.toasts.imported', { name: importName }));
      const list = await SkillsApi.listSkills();
      setSkills(list);
      handleClose();
    } catch (e: unknown) {
      const failure = skillRequestFailure(e);
      const message = getUserFacingErrorMessage(e, t('workspace.skills.toasts.importError'));
      if (failure.status === 409 && /changed since/i.test(failure.detail ?? '')) {
        // The source changed since the preview: preview it again before saving.
        clearPreview();
        setError(message);
      } else if (failure.status === 409) {
        // The name is taken or reserved: the preview stays, so the name can be changed and saved again.
        setError(message);
      } else {
        toastApiFailure(e, t('workspace.skills.toasts.importError'));
      }
    } finally {
      setFinalizing(false);
    }
  }, [preview, finalizing, importName, tab, npmCommand, url, file, setSkills, handleClose, clearPreview, t]);

  const canPreview =
    (tab === 'npm' && npmCommand.trim().length > 0) ||
    (tab === 'url' && url.trim().length > 0) ||
    (tab === 'upload' && !!file);

  return (
    <AppDialog
      open={importDialogOpen}
      onOpenChange={(v) => !v && handleClose()}
      title={t('workspace.skills.import.title')}
      description={t('workspace.skills.import.description')}
      busy={finalizing}
      footer={
        <>
          <Button intent="secondary" onClick={handleClose} disabled={finalizing}>
            {t('action.cancel')}
          </Button>
          {preview ? (
            <Button onClick={handleFinalize} loading={finalizing} disabled={!isValidSkillName(importName)}>
              {(preview.refused ?? []).length > 0
                ? t('workspace.skills.import.confirmWithoutRefused')
                : t('workspace.skills.import.confirmImport')}
            </Button>
          ) : (
            <Button onClick={handlePreview} disabled={!canPreview} loading={previewing}>
              {t('workspace.skills.import.preview')}
            </Button>
          )}
        </>
      }
    >
      <Flex direction="column" gap="4">
        <Tabs.Root
          value={tab}
          onValueChange={(v) => {
            setTab(v as ImportSourceTab);
            clearPreview();
          }}
        >
          <AnimatedTabsList style={{ marginBottom: 'var(--space-4)' }}>
            <Tabs.Trigger value="npm">{t('workspace.skills.import.tabNpm')}</Tabs.Trigger>
            <Tabs.Trigger value="url">{t('workspace.skills.import.tabUrl')}</Tabs.Trigger>
            <Tabs.Trigger value="upload">{t('workspace.skills.import.tabUpload')}</Tabs.Trigger>
          </AnimatedTabsList>

          <Tabs.Content value="npm">
            <FormField label={t('workspace.skills.import.npmLabel')}>
              <FormFieldTextField
                size="2"
                placeholder="npm install @acme/pdf-skill  ·  or just: pdf-skill"
                value={npmCommand}
                onChange={(e) => {
                  setNpmCommand(e.target.value);
                  clearPreview();
                }}
              />
            </FormField>
            <Text size="1" style={{ color: 'var(--text-secondary)', marginTop: 4, display: 'block' }}>
              {t('workspace.skills.import.npmHint')}
            </Text>
          </Tabs.Content>

          <Tabs.Content value="url">
            <FormField label={t('workspace.skills.import.urlLabel')}>
              <FormFieldTextField
                size="2"
                placeholder="https://example.com/my-skill.zip"
                value={url}
                onChange={(e) => {
                  setUrl(e.target.value);
                  clearPreview();
                }}
              />
            </FormField>
          </Tabs.Content>

          <Tabs.Content value="upload">
            <FormField label={t('workspace.skills.import.uploadLabel')}>
              <Flex direction="column" gap="2">
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".zip,.tar,.tar.gz,.tgz"
                  style={{ display: 'none' }}
                  onChange={(e) => {
                    setFile(e.target.files?.[0] ?? null);
                    clearPreview();
                  }}
                />
                <Button intent="secondary" icon="upload_file" onClick={() => fileInputRef.current?.click()} style={{ justifyContent: 'flex-start' }}>
                  {file ? file.name : t('workspace.skills.import.chooseFile')}
                </Button>
              </Flex>
            </FormField>
          </Tabs.Content>
        </Tabs.Root>

        {error && (
          <Notice tone="danger" role="alert">
            {error}
          </Notice>
        )}

        {preview && (
          <ImportPreviewCard
            preview={preview}
            importName={importName}
            onImportNameChange={(name) => {
              setImportName(name);
              setError(null);
            }}
            onDiscard={() => {
              setPreview(null);
              setImportName('');
            }}
          />
        )}

      </Flex>
    </AppDialog>
  );
}

function ImportPreviewCard({
  preview,
  importName,
  onImportNameChange,
  onDiscard,
}: {
  preview: ImportPreview;
  importName: string;
  onImportNameChange: (name: string) => void;
  onDiscard: () => void;
}) {
  const { t } = useTranslation();
  // Every file with its size; a server that lists no `files` names only the text ones.
  const files: { path: string; size: number | null; warning?: string | null }[] =
    preview.files ?? Object.keys(asRecord(preview.resources)).map((path) => ({ path, size: null }));
  const refused = preview.refused ?? [];
  const nameError = importName.length > 0 && !isValidSkillName(importName)
    ? t('workspace.skills.import.nameInvalid')
    : undefined;

  return (
    <Card padding="sm" surface="subtle">
      <Flex direction="column" gap="2">
        <Flex align="center" justify="between">
          <Flex align="center" gap="2">
            <MaterialIcon name="psychology" size={16} color="var(--text-secondary)" />
            <Badge>v{preview.version}</Badge>
          </Flex>
          <IconButton icon="close" aria-label={t('common.discard')} tooltip onClick={onDiscard} />
        </Flex>

        <FormField label={t('workspace.skills.form.name')} required error={nameError}>
          <FormFieldTextField
            size="2"
            value={importName}
            placeholder={t('workspace.skills.form.namePlaceholder')}
            onChange={(e) => onImportNameChange(e.target.value.trim())}
          />
        </FormField>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('workspace.skills.import.nameHint')}
        </Text>
        {importName && importName !== preview.name && (
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('workspace.skills.import.originalName', { name: preview.name })}
          </Text>
        )}

        <Text size="1" style={{ color: 'var(--text-secondary)' }}>{preview.description}</Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('workspace.skills.import.source', { source: preview.sourceLabel })} · {t('workspace.skills.import.resourceCount', { count: files.length })}
        </Text>
        {files.length > 0 && (
          <Flex
            direction="column"
            gap="1"
            role="list"
            aria-label={t('workspace.skills.import.filesLabel')}
            style={{ maxHeight: 160, overflowY: 'auto' }}
          >
            {files.map((f) => (
              <Flex key={f.path} role="listitem" direction="column">
                <Flex align="center" justify="between" gap="2">
                  <Text size="1" style={{ color: 'var(--text-primary)', fontFamily: 'monospace', overflowWrap: 'anywhere' }}>{f.path}</Text>
                  {f.size !== null && (
                    <Text size="1" style={{ color: 'var(--text-secondary)', flexShrink: 0 }}>
                      {f.size === 0 ? '0 B' : formatSize(f.size)}
                    </Text>
                  )}
                </Flex>
                {f.warning && (
                  <Text size="1" style={{ color: 'var(--amber-a11)' }}>⚠ {f.warning}</Text>
                )}
              </Flex>
            ))}
          </Flex>
        )}

        {refused.length > 0 && (
          <Flex direction="column" gap="1" role="list" aria-label={t('workspace.skills.import.refusedTitle')}>
            <Text size="1" weight="medium" style={{ color: 'var(--red-a11)' }}>{t('workspace.skills.import.refusedTitle')}</Text>
            {refused.map((r) => (
              <Text key={r.path} role="listitem" size="1" style={{ color: 'var(--red-a11)', overflowWrap: 'anywhere' }}>
                {r.reason}
              </Text>
            ))}
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('workspace.skills.import.refusedNote')}</Text>
          </Flex>
        )}

        {preview.warnings.length > 0 && (
          <Flex direction="column" gap="1" style={{ marginTop: 4 }}>
            {preview.warnings.map((w, i) => (
              <Flex key={i} align="start" gap="1">
                <MaterialIcon name="warning" size={14} color="var(--amber-11)" style={{ marginTop: 1 }} />
                <Text size="1" style={{ color: 'var(--amber-11)' }}>
                  {w}
                </Text>
              </Flex>
            ))}
          </Flex>
        )}

        <SkillFindings findings={preview.findings ?? []} />
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('workspace.skills.scan.importNote')}</Text>
      </Flex>
    </Card>
  );
}
