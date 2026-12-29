'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Checkbox, Flex, Switch, Text, TextArea } from '@radix-ui/themes';
import { IconTile } from '@/app/components/ui/icon-tile';
import { CopyField } from '@/app/(main)/workspace/components/copy-field';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { SecretTextField } from '@/app/components/ui/secret-text-field';
import { toast } from '@/lib/store/toast-store';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  FormField,
  FormFieldTextArea,
  FormFieldTextField,
  SelectDropdown,
  WorkspaceRightPanel,
} from '../../components';
import { ApiToolsetsApi } from '../api';
import {
  NO_AUTH_SCHEME,
  MAX_TIMEOUT_SECONDS,
  authSchemeOptions,
  buildPayload,
  defaultOperationSelection,
  forcesSharedCredential,
  formFromConfig,
  formFromSpec,
  formProblems,
  isLoopbackUrl,
  isOAuth2,
  operationsNeedingAuth,
  rebaseFormOnSpec,
  toggleOperation,
  usesSignIn,
  withAuthScheme,
  type FormProblem,
  type ToolsetForm,
} from '../toolset-form';
import type { ApiCompiledSpec, ApiToolsetConfig } from '../types';
import { ApiOperationsChecklist } from './api-operations-checklist';

const SPEC_FILE_TYPES = '.json,.yaml,.yml,application/json,application/yaml,text/yaml';
const OAUTH_CALLBACK_PATH = '/api-toolsets/oauth/callback/';
/** The Acme Helpdesk reference spec, kept equal to integration-tests/openapi_fixture/openapi.yaml by a test there. */
const SAMPLE_SPECS = [
  { format: 'yaml', href: '/samples/api-action-sample.yaml' },
  { format: 'json', href: '/samples/api-action-sample.json' },
] as const;

interface ApiToolsetEditorPanelProps {
  open: boolean;
  /** null adds a new toolset. */
  editingId: string | null;
  onOpenChange: (open: boolean) => void;
  onSaved: () => void;
}

/** Add or change an API action: read the spec, then say where and how to call the API and which operations agents get. */
export function ApiToolsetEditorPanel({ open, editingId, onOpenChange, onSaved }: ApiToolsetEditorPanelProps) {
  const { t } = useTranslation();
  const [specText, setSpecText] = useState('');
  // The spec text that was compiled, so a later edit to the text box can't slip into the save unchecked.
  const [preview, setPreview] = useState<{ spec: string; compiled: ApiCompiledSpec } | null>(null);
  const [config, setConfig] = useState<ApiToolsetConfig | null>(null);
  const [form, setForm] = useState<ToolsetForm | null>(null);
  const [replacingSpec, setReplacingSpec] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [validating, setValidating] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setSpecText('');
    setPreview(null);
    setConfig(null);
    setForm(null);
    setReplacingSpec(false);
    setError(null);
    if (!editingId) return;
    let cancelled = false;
    ApiToolsetsApi.getConfig(editingId)
      .then((loaded) => {
        if (cancelled) return;
        setConfig(loaded);
        setForm(formFromConfig(loaded));
      })
      .catch((e) => {
        if (!cancelled) setError(getUserFacingErrorMessage(e, t('workspace.apiToolsets.toasts.loadError')));
      });
    return () => {
      cancelled = true;
    };
  }, [open, editingId, t]);

  const compiled = preview?.compiled ?? null;
  const operations = compiled?.operations ?? config?.operations ?? [];
  // Without a new spec, the backend keeps the stored scheme, so it is the only choice.
  const schemes = compiled ? authSchemeOptions(compiled) : config ? [config.authScheme] : [];
  const scheme = schemes.find((s) => s.name === form?.authSchemeName) ?? NO_AUTH_SCHEME;
  const authType = scheme.type;
  const selected = useMemo(() => new Set(form?.operations ?? []), [form?.operations]);
  const problems = form ? formProblems(form, authType) : [];
  const unreachable = form ? operationsNeedingAuth(operations, form.operations, authType) : [];
  const showSpecInput = !form || replacingSpec;
  // Save sends the spec that was read; text typed after that must be read first, or it is lost.
  const specUnread = replacingSpec && specText.trim() !== '' && specText !== preview?.spec;

  const update = (patch: Partial<ToolsetForm>) => setForm((f) => (f ? { ...f, ...patch } : f));

  const readFile = async (file: File | undefined) => {
    if (file) setSpecText(await file.text());
  };

  const handlePreview = async () => {
    const spec = specText;
    setValidating(true);
    setError(null);
    try {
      const result = await ApiToolsetsApi.validateSpec(spec);
      setPreview({ spec, compiled: result });
      setForm((f) => (f ? rebaseFormOnSpec(f, result) : formFromSpec(result)));
      setReplacingSpec(false);
    } catch (e) {
      setError(getUserFacingErrorMessage(e, t('workspace.apiToolsets.editor.validateError')));
    } finally {
      setValidating(false);
    }
  };

  const handleSave = async () => {
    if (!form || problems.length > 0 || specUnread) return;
    setSaving(true);
    setError(null);
    try {
      const payload = buildPayload(form, authType, preview?.spec);
      if (editingId) await ApiToolsetsApi.updateInstance(editingId, payload);
      else await ApiToolsetsApi.createInstance(payload);
      toast.success(t(editingId ? 'workspace.apiToolsets.toasts.updated' : 'workspace.apiToolsets.toasts.created'));
      onSaved();
      onOpenChange(false);
    } catch (e) {
      setError(getUserFacingErrorMessage(e, t('workspace.apiToolsets.toasts.saveError')));
    } finally {
      setSaving(false);
    }
  };

  const problemText = (problem: FormProblem) => t(`workspace.apiToolsets.editor.problems.${problem}`);
  const specSummary = compiled
    ? { title: compiled.title, version: compiled.version, openapi: compiled.openapiVersion }
    : config
      ? { title: config.specTitle, version: config.specVersion, openapi: config.openapiVersion }
      : null;
  const callbackUrl = `${typeof window !== 'undefined' ? window.location.origin : ''}${OAUTH_CALLBACK_PATH}`;

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={(v) => !saving && onOpenChange(v)}
      title={t(editingId ? 'workspace.apiToolsets.editor.editTitle' : 'workspace.apiToolsets.editor.addTitle')}
      icon={<MaterialIcon name="api" size={20} color="var(--accent-11)" />}
      primaryLabel={t(editingId ? 'common.save' : 'workspace.apiToolsets.editor.create')}
      secondaryLabel={t('common.cancel')}
      primaryDisabled={!form || problems.length > 0 || specUnread}
      primaryTooltip={
        specUnread
          ? t('workspace.apiToolsets.editor.specUnread')
          : problems.length > 0
            ? problemText(problems[0])
            : undefined
      }
      primaryLoading={saving}
      onPrimaryClick={() => void handleSave()}
      onSecondaryClick={() => onOpenChange(false)}
    >
      <Flex direction="column" gap="6" style={{ minWidth: 0, padding: '4px 0' }}>
        <SettingsSection
          title={t('workspace.apiToolsets.editor.spec')}
          description={t(form ? 'workspace.apiToolsets.editor.specLoadedHint' : 'workspace.apiToolsets.editor.specHint')}
          rightAction={
            form ? (
              <Button
                intent="secondary"
                size="sm"
                icon={replacingSpec ? 'close' : 'upload_file'}
                onClick={() => setReplacingSpec((v) => !v)}
              >
                {t(replacingSpec ? 'common.cancel' : 'workspace.apiToolsets.editor.replaceSpec')}
              </Button>
            ) : null
          }
        >
          {specSummary ? (
            <Flex align="center" gap="3">
              <IconTile icon="description" tone="accent" />
              <Flex direction="column" style={{ minWidth: 0 }}>
                <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>
                  {specSummary.title}
                </Text>
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.apiToolsets.editor.specSummary', {
                    version: specSummary.version || '—',
                    openapi: specSummary.openapi,
                    count: operations.length,
                  })}
                </Text>
              </Flex>
            </Flex>
          ) : null}

          {showSpecInput ? (
            <>
              <input
                ref={fileInputRef}
                type="file"
                accept={SPEC_FILE_TYPES}
                hidden
                onChange={(e) => {
                  void readFile(e.target.files?.[0]);
                  e.target.value = '';
                }}
              />
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                onDragOver={(e) => {
                  e.preventDefault();
                  setDragOver(true);
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={(e) => {
                  e.preventDefault();
                  setDragOver(false);
                  void readFile(e.dataTransfer.files?.[0]);
                }}
                className="hover-fill"
                style={{
                  appearance: 'none',
                  margin: 0,
                  font: 'inherit',
                  color: 'inherit',
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'center',
                  gap: 'var(--space-1)',
                  padding: 'var(--space-5) var(--space-4)',
                  border: `1px dashed ${dragOver ? 'var(--accent-8)' : 'var(--border-strong, var(--border-default))'}`,
                  borderRadius: 'var(--radius-2)',
                  background: dragOver ? 'var(--accent-a2)' : 'var(--color-surface)',
                  cursor: 'pointer',
                }}
              >
                <MaterialIcon name="upload_file" size={24} color="var(--accent-11)" />
                <Text size="2" weight="medium">
                  {t('workspace.apiToolsets.editor.dropFile')}
                </Text>
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.apiToolsets.editor.dropFileHint')}
                </Text>
              </button>
              <Flex align="center" justify="between" gap="2" wrap="wrap">
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.apiToolsets.editor.sampleHint')}
                </Text>
                <Flex gap="2">
                  {SAMPLE_SPECS.map(({ format, href }) => (
                    <Button intent="secondary" size="sm" key={format} asChild>
                      <a href={href} download>
                        <MaterialIcon name="download" size={14} />
                        {t(`workspace.apiToolsets.editor.sample.${format}`)}
                      </a>
                    </Button>
                  ))}
                </Flex>
              </Flex>
              <TextArea
                aria-label={t('workspace.apiToolsets.editor.spec')}
                size="2"
                rows={6}
                value={specText}
                onChange={(e) => setSpecText(e.target.value)}
                placeholder={t('workspace.apiToolsets.editor.specPlaceholder')}
                style={{ fontFamily: 'var(--code-font-family)', fontSize: 'var(--font-size-1)' }}
              />
              <Flex justify="end">
                <Button
                  icon="auto_awesome"
                  disabled={!specText.trim()}
                  loading={validating}
                  loadingLabel={t('workspace.apiToolsets.editor.previewing')}
                  onClick={() => void handlePreview()}
                >
                  {t('workspace.apiToolsets.editor.preview')}
                </Button>
              </Flex>
            </>
          ) : null}

          {compiled && compiled.warnings.length > 0 ? (
            <Notice tone="warning" title={t('workspace.apiToolsets.editor.warnings')}>
              <Flex direction="column" gap="1">
                {compiled.warnings.map((w) => (
                  <span key={w}>{w}</span>
                ))}
              </Flex>
            </Notice>
          ) : null}
        </SettingsSection>

        {error ? (
          <Notice tone="danger" role="alert">
            {error}
          </Notice>
        ) : null}

        {form ? (
          <>
            <SettingsSection title={t('workspace.apiToolsets.editor.detailsHeading')}>
              <FormField label={t('workspace.apiToolsets.editor.name')} required>
                <FormFieldTextField size="2" value={form.name} onChange={(e) => update({ name: e.target.value })} />
              </FormField>
              <FormField
                label={t('workspace.apiToolsets.editor.description')}
                optional
                description={t('workspace.apiToolsets.editor.descriptionHint')}
              >
                <FormFieldTextArea size="2" rows={2} value={form.description} onChange={(e) => update({ description: e.target.value })} />
              </FormField>
              <FormField
                label={t('workspace.apiToolsets.editor.baseUrl')}
                required
                description={t('workspace.apiToolsets.editor.baseUrlHint')}
              >
                <FormFieldTextField
                  size="2"
                  value={form.baseUrl}
                  placeholder="https://api.example.com"
                  onChange={(e) => update({ baseUrl: e.target.value })}
                  style={{ fontFamily: 'var(--code-font-family)' }}
                />
              </FormField>
              {isLoopbackUrl(form.baseUrl) ? (
                <Notice tone="warning">
                  {t('workspace.apiToolsets.editor.loopbackHint')}
                </Notice>
              ) : null}
              {compiled && compiled.servers.length > 1 ? (
                <Flex gap="2" wrap="wrap">
                  {compiled.servers.map((server) => (
                    <Button
                      intent="secondary"
                      size="sm"
                      key={server.url}
                      title={server.description || undefined}
                      onClick={() => update({ baseUrl: server.url })}
                      style={{ fontFamily: 'var(--code-font-family)' }}
                    >
                      {server.url}
                    </Button>
                  ))}
                </Flex>
              ) : null}
            </SettingsSection>

            <SettingsSection
              title={t('workspace.apiToolsets.editor.authScheme')}
              description={t(compiled ? 'workspace.apiToolsets.editor.authSchemeHint' : 'workspace.apiToolsets.editor.authSchemeLocked')}
            >
              <SelectDropdown
                value={form.authSchemeName}
                disabled={!compiled}
                options={schemes.map((s) => ({
                  value: s.name,
                  label:
                    s.type === 'none'
                      ? t('workspace.apiToolsets.authType.none')
                      : `${t(`workspace.apiToolsets.authType.${s.type}`)} · ${s.name}`,
                  description: s.description || undefined,
                }))}
                onChange={(name) => {
                  const next = schemes.find((s) => s.name === name);
                  if (next) setForm((f) => (f ? withAuthScheme(f, next) : f));
                }}
              />

              {isOAuth2(authType) && Object.keys(scheme.scopes).length > 0 ? (
                <FormField label={t('workspace.apiToolsets.editor.scopes')} optional>
                  <Flex direction="column" gap="2">
                    {Object.entries(scheme.scopes).map(([scope, description]) => (
                      <Text as="label" size="2" key={scope}>
                        <Flex gap="2" align="start">
                          <Checkbox
                            checked={form.scopes.includes(scope)}
                            onCheckedChange={(checked) =>
                              update({
                                scopes: checked === true ? [...form.scopes, scope] : form.scopes.filter((s) => s !== scope),
                              })
                            }
                          />
                          <Text style={{ overflowWrap: 'anywhere' }}>
                            <Text style={{ fontFamily: 'var(--code-font-family)' }}>{scope}</Text>
                            {description ? <Text style={{ color: 'var(--text-secondary)' }}> — {description}</Text> : null}
                          </Text>
                        </Flex>
                      </Text>
                    ))}
                  </Flex>
                </FormField>
              ) : null}

              {usesSignIn(authType) ? (
                <>
                  <FormField
                    label={t('workspace.apiToolsets.editor.redirectUrl')}
                    description={t('workspace.apiToolsets.editor.redirectUrlHint')}
                  >
                    {({ id }) => <CopyField id={id} value={callbackUrl} copyLabel={t('common.copy')} />}
                  </FormField>
                  <FormField label={t('workspace.apiToolsets.editor.oauthClientId')} required>
                    <FormFieldTextField size="2" value={form.oauthClientId} onChange={(e) => update({ oauthClientId: e.target.value })} />
                  </FormField>
                  <FormField label={t('workspace.apiToolsets.editor.oauthClientSecret')} optional>
                    <SecretTextField
                      size="2"
                      value={form.oauthClientSecret}
                      placeholder={config?.hasOauthClientSecret ? t('workspace.apiToolsets.editor.keepSecret') : undefined}
                      onChange={(e) => update({ oauthClientSecret: e.target.value })}
                    />
                  </FormField>
                </>
              ) : null}

              {authType !== 'none' ? (
                <Text as="label" size="2">
                  <Flex gap="3" align="start">
                    <Switch
                      checked={forcesSharedCredential(authType) || form.useSharedCredential}
                      disabled={forcesSharedCredential(authType)}
                      onCheckedChange={(checked) => update({ useSharedCredential: checked })}
                    />
                    <Flex direction="column" gap="1">
                      <Text weight="medium">{t('workspace.apiToolsets.editor.sharedCredential')}</Text>
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {t(
                          forcesSharedCredential(authType)
                            ? 'workspace.apiToolsets.editor.sharedCredentialForced'
                            : 'workspace.apiToolsets.editor.sharedCredentialHint',
                        )}
                      </Text>
                    </Flex>
                  </Flex>
                </Text>
              ) : (
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.apiToolsets.editor.noAuthHint')}
                </Text>
              )}
            </SettingsSection>

            <SettingsSection
              title={t('workspace.apiToolsets.editor.operations', { selected: selected.size, total: operations.length })}
              description={t('workspace.apiToolsets.editor.operationsHint')}
              rightAction={
                <Flex gap="1">
                  <Button
                    intent="quiet"
                    size="sm"
                    onClick={() => update({ operations: defaultOperationSelection(operations, authType) })}
                  >
                    {t('workspace.apiToolsets.editor.selectReads')}
                  </Button>
                  <Button
                    intent="quiet"
                    size="sm"
                    onClick={() => update({ operations: operations.map((op) => op.toolName) })}
                  >
                    {t('workspace.apiToolsets.editor.selectAll')}
                  </Button>
                  <Button intent="quiet" size="sm" onClick={() => update({ operations: [] })}>
                    {t('workspace.apiToolsets.editor.selectNone')}
                  </Button>
                </Flex>
              }
            >
              {unreachable.length > 0 ? (
                <Notice
                  tone="warning"
                  icon="lock"
                  action={
                    <Button
                      intent="secondary"
                      size="sm"
                      onClick={() => {
                        const drop = new Set(unreachable.map((op) => op.toolName));
                        update({ operations: form.operations.filter((name) => !drop.has(name)) });
                      }}
                    >
                      {t('workspace.apiToolsets.editor.deselectUnreachable')}
                    </Button>
                  }
                >
                  {t('workspace.apiToolsets.editor.unreachableWarning', { count: unreachable.length })}
                </Notice>
              ) : null}
              <ApiOperationsChecklist
                operations={operations}
                selected={selected}
                flagSecured={authType === 'none'}
                onToggle={(name, checked) =>
                  update({ operations: toggleOperation(operations, form.operations, name, checked) })
                }
              />
              <Flex gap="4" wrap="wrap">
                {(['read', 'write', 'destructive'] as const).map((kind) => (
                  <Text key={kind} size="1" style={{ color: 'var(--text-secondary)' }}>
                    <Text weight="medium" style={{ color: 'var(--text-secondary)' }}>
                      {t(`workspace.apiToolsets.kind.${kind}`)}
                    </Text>
                    {' — '}
                    {t(`workspace.apiToolsets.kindPolicy.${kind}`)}
                  </Text>
                ))}
              </Flex>
            </SettingsSection>

            <SettingsSection title={t('workspace.apiToolsets.editor.advancedHeading')}>
              <FormField
                label={t('workspace.apiToolsets.editor.timeout')}
                description={t('workspace.apiToolsets.editor.timeoutHint', { max: MAX_TIMEOUT_SECONDS })}
              >
                <FormFieldTextField
                  size="2"
                  type="number"
                  min={1}
                  max={MAX_TIMEOUT_SECONDS}
                  value={String(form.timeoutSeconds)}
                  onChange={(e) => update({ timeoutSeconds: Number(e.target.value) })}
                  style={{ maxWidth: 120 }}
                />
              </FormField>
            </SettingsSection>
          </>
        ) : null}
      </Flex>
    </WorkspaceRightPanel>
  );
}
