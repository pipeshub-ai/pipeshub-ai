'use client';

import { asRecord } from '@/lib/utils/safe';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import { useTranslation } from 'react-i18next';
import { Badge, Box, Button, Flex, Select, Switch, Tabs, Text, VisuallyHidden } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { FormFieldsSkeleton } from '@/app/components/data-display/page-skeletons';
import { LoadingButton } from '@/app/components/ui/loading-button';
import {
  ConfirmationDialog,
  DestructiveTypedConfirmationDialog,
  FormField,
  FormFieldSelectTrigger,
  FormFieldTextArea,
  FormFieldTextField,
  SettingsRow,
  TagInput,
  WorkspaceRightPanel,
} from '../../../components';
import type { TagItem } from '../../../components';
import { useWorkspaceDrawerNestedModalHost } from '../../../components/workspace-right-panel';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { useFeatureFlagsStore, selectAgentHarnessOn } from '@/lib/store/feature-flags-store';
import { SkillFileUpload } from '@/config';
import { useSkillsStore } from '../store';
import { SkillsApi, isSkillConflictError, skillInUseOf, stagedFileRefusal, type StagedSkillFile } from '../api';
import { MAX_SKILL_DESCRIPTION_LENGTH, MAX_SKILL_NAME_LENGTH, SKILL_NAME_RE } from '../types';
import type {
  EditorTab,
  Skill,
  SkillStatus,
  SkillUsage,
  SkillVersionSummary,
  SkillWritePayload,
} from '../types';
import { canToggleSkillAvailability } from '../skill-availability';
import { isAssignedToAgents, isRequiredByOtherSkills, namesWithHidden } from '../usage';
import { MarkdownEditor } from './markdown-editor';
import { SkillCommandTab, commandProblem } from './skill-command-tab';
import { useCommandCatalog } from '@/chat/commands';
import { formatSize } from '@/lib/utils/formatters';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';
import { appLocale } from '@/lib/utils/app-locale';

const EMPTY_SKILL: Skill = {
  name: '',
  description: '',
  version: '1.0.0',
  category: null,
  subcategory: null,
  tags: [],
  status: 'active',
  source: 'manual',
  license: null,
  compatibility: null,
  allowedTools: null,
  related: [],
  requires: [],
  concepts: [],
  deprecatedReason: null,
  replacedBy: null,
  createdAt: null,
  updatedAt: null,
  packName: null,
  packVersion: null,
  invocation: { user: false, model: true },
  arguments: [],
  body: '',
  resources: {},
};

/** What "Try it" sends: the saved command, so it is offered only while nothing it expands from is edited. */
const commandSnapshot = (skill: Skill): string =>
  JSON.stringify([skill.body, skill.invocation, skill.arguments]);

/** What the author can change in the form and must save: compared with what was loaded to tell an unsaved edit. */
const formSnapshot = (skill: Skill, name: string): string =>
  JSON.stringify([
    name, skill.description, skill.body, skill.category, skill.subcategory, skill.tags, skill.license,
    skill.compatibility, skill.allowedTools, skill.related, skill.requires, skill.concepts, skill.invocation,
    skill.arguments,
  ]);

const toTagItems = (values: string[]): TagItem[] => values.map((v) => ({ id: v, value: v }));
const fromTagItems = (items: TagItem[]): string[] => items.map((i) => i.value.trim()).filter(Boolean);

/** Keep the tab chrome visible; Radix `Tabs.List` has `overflow: hidden`, so it otherwise flex-shrinks to 0 when a taller tab (Metadata) is selected. */
const TAB_LIST_STYLE: CSSProperties = {
  borderBottom: '1px solid var(--olive-3)',
  marginBottom: 'var(--space-3)',
  flexShrink: 0,
};

const TAB_CONTENT_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  overflowY: 'auto',
};

const CONTENT_TAB_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  overflow: 'hidden',
  flexDirection: 'column',
};

/** A file staged in the "New skill" form: what is sent, its size, and why the server refused it, if it did. */
type StagedFile = StagedSkillFile & { size: number; error?: string };

const MiB = 1024 * 1024;
/** The server's caps (Python's skill validator): per file, per skill with SKILL.md, and files beside SKILL.md. */
const STAGED_FILE_MAX_BYTES = 25 * MiB;
const STAGED_TOTAL_MAX_BYTES = 50 * MiB;
const STAGED_MAX_FILES = 499;
/** What SKILL.md adds to its description and body: the frontmatter keys and the other fields, generously. */
const SKILL_MD_OVERHEAD_BYTES = 4096;

const utf8Bytes = (text: string): number => new TextEncoder().encode(text).length;

/** The server's path rules (Python's `SkillValidator.validate_resource_path`). */
const STAGED_PATH_MAX_CHARS = 255;
const STAGED_PATH_MAX_DEPTH = 32;
// C0 controls, DEL, the C1 controls, and the bidirectional overrides and isolates.
const UNSAFE_PATH_CHARS = /[\u0000-\u001f\u007f-\u009f‪-‮⁦-⁩]/;
// Marks that show nothing: zero-width space, the left-to-right / right-to-left / Arabic letter marks, the BOM.
const INVISIBLE_PATH_CHARS = /[​‎‏؜﻿]/;

/** A staged file's path as the server keys it: Unicode NFC (a file picked on macOS may be named in NFD). */
export const stagedPath = (path: string): string => path.normalize('NFC');

/** Two paths that are one file to a skill: the same once NFC-normalised and case-folded (the server refuses both). */
export const stagedPathAlias = (path: string): string => path.normalize('NFC').toUpperCase().toLowerCase();

/** Why a skill cannot hold a file at `path` (the server's own rules, checked before anything is sent), or null. */
export function stagedPathProblem(path: string): string | null {
  // Python counts code points, as spreading a string does.
  if ([...path].length > STAGED_PATH_MAX_CHARS) return 'workspace.skills.resources.pathTooLong';
  if (UNSAFE_PATH_CHARS.test(path) || INVISIBLE_PATH_CHARS.test(path)) {
    return 'workspace.skills.resources.pathHiddenChars';
  }
  if (path.startsWith('/')) return 'workspace.skills.resources.pathAbsolute';
  if (path.includes('\\')) return 'workspace.skills.resources.pathBackslash';
  const parts = path.split('/');
  if (parts.some((part) => part === '..' || part === '.' || part === '')) {
    return 'workspace.skills.resources.pathTraversal';
  }
  if (stagedPathAlias(path) === stagedPathAlias('SKILL.md')) return 'workspace.skills.resources.pathReserved';
  if (parts.length > STAGED_PATH_MAX_DEPTH) return 'workspace.skills.resources.pathTooDeep';
  return null;
}

/** What the skill will hold: SKILL.md (about `skillMdBytes`) and every file. */
const stagedBytes = (files: StagedFile[], skillMdBytes: number): number =>
  files.reduce((sum, f) => sum + f.size, skillMdBytes);

const sizeLabel = (bytes: number): string => (bytes === 0 ? '0 B' : formatSize(bytes));

// ========================================
// Component
// ========================================

export function SkillEditorPanel() {
  const { t } = useTranslation();
  const harnessOn = useFeatureFlagsStore(selectAgentHarnessOn);
  const { editorOpen, editingSkillName, editorTab, editorPrefill, closeEditor, setEditorTab, setSkills } = useSkillsStore();
  const isEditMode = !!editingSkillName;

  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [skill, setSkill] = useState<Skill>(EMPTY_SKILL);
  const [name, setName] = useState('');
  const [savedCommand, setSavedCommand] = useState<string | null>(null);
  // Files added while the skill is being created, sent with Create.
  const [staged, setStaged] = useState<StagedFile[]>([]);
  // A required field says it is empty only once the author has typed in it: clicking past it (to a tab) says nothing.
  const [touched, setTouched] = useState<{ name?: boolean; description?: boolean }>({});
  // The share of a create with files sent so far, shown on the Create button.
  const [uploadProgress, setUploadProgress] = useState<number | null>(null);
  // The form as it was loaded (null while a skill loads, or when it failed to): an edit since then is asked about on close.
  const [baseline, setBaseline] = useState<string | null>(null);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const formRef = useRef<HTMLDivElement>(null);

  const nestedHost = useWorkspaceDrawerNestedModalHost(editorOpen);
  // Moves on each time the editor is closed, opened or pointed at another skill: a save that ends after the editor
  // moved on leaves it as it is (it must not reopen it, or mark the files of another draft).
  const editorSession = useRef(0);
  // The same session as rendered: a callback a child holds from an earlier render (a file change or a rollback that
  // ends late) carries the session it was made in, which no later session matches, even one on the same skill.
  const [renderedSession, setRenderedSession] = useState(0);
  useEffect(() => {
    editorSession.current += 1;
    setRenderedSession(editorSession.current);
  }, [editorOpen, editingSkillName, editorPrefill]);

  // The skill the editor shows now. A "changed elsewhere" toast stays up until clicked, so its Reload
  // must not load one skill into an editor since closed or opened on another.
  const shownSkillRef = useRef<string | null>(null);
  const editorSessionRef = useRef(0);
  useEffect(() => {
    shownSkillRef.current = editorOpen && isEditMode ? editingSkillName : null;
    // A new editing session (closed, reopened, another skill): a Reload started
    // in the old one must not overwrite what is typed in this one.
    editorSessionRef.current += 1;
  }, [editorOpen, isEditMode, editingSkillName]);

  const applyLoaded = useCallback((data: Skill) => {
    const loaded = { ...EMPTY_SKILL, ...data };
    setSkill(loaded);
    setName(data.name);
    setSavedCommand(commandSnapshot(loaded));
    setBaseline(formSnapshot(loaded, data.name));
  }, []);

  const refreshCatalog = useCallback(async () => {
    try {
      const list = await SkillsApi.listSkills();
      setSkills(list);
    } catch {
      // Non-fatal — the panel already reflects the latest save.
    }
  }, [setSkills]);

  useEffect(() => {
    if (!editorOpen) return;
    setStaged([]);
    setTouched({});
    setConfirmDiscard(false);
    setBaseline(null);
    if (!isEditMode) {
      const initial: Skill = editorPrefill
        ? {
            ...EMPTY_SKILL,
            description: editorPrefill.prefillDescription ?? '',
            body: editorPrefill.prefillBody ?? '',
            category: editorPrefill.prefillCategory ?? null,
            subcategory: editorPrefill.prefillSubcategory ?? null,
            tags: editorPrefill.prefillTags ?? [],
            ...(editorPrefill.prefillCommand ? { invocation: { user: true, model: false } } : {}),
          }
        : EMPTY_SKILL;
      const initialName = editorPrefill?.prefillName ?? '';
      setSkill(initial);
      setName(initialName);
      setBaseline(formSnapshot(initial, initialName));
      return;
    }
    setLoading(true);
    SkillsApi.getSkill(editingSkillName!)
      .then(applyLoaded)
      .catch((error) => toastApiFailure(error, t('workspace.skills.toasts.loadError')))
      .finally(() => setLoading(false));
  }, [editorOpen, isEditMode, editingSkillName, editorPrefill, applyLoaded, t]);

  // A viewer reads and uses a skill shared with them; an editor changes its content and files; only its owner
  // shares, disables or deletes it.
  const isViewer = skill.role === 'viewer';
  const isShared = isViewer || skill.role === 'editor';
  const isReadOnly = skill.source === 'builtin' || isViewer;
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const showAvailability = isEditMode && canToggleSkillAvailability(skill, isAdmin);
  const skills = useSkillsStore((s) => s.skills);
  const trimmedName = name.trim();
  const sameName = skills.filter((s) => s.name === trimmedName);
  // The server refuses these too; said here, under the field, before Create is offered.
  const nameRuleError = isEditMode || !trimmedName
    ? undefined
    : trimmedName.length > MAX_SKILL_NAME_LENGTH
      ? t('workspace.skills.form.nameTooLong', { max: MAX_SKILL_NAME_LENGTH })
      : !SKILL_NAME_RE.test(trimmedName)
        ? t('workspace.skills.import.nameInvalid')
        : sameName.some((s) => s.source === 'builtin')
          ? t('workspace.skills.form.nameReserved', { name: trimmedName })
          : sameName.length > 0
            ? t('workspace.skills.form.nameTaken', { name: trimmedName })
            : undefined;
  const dirty =
    !isReadOnly &&
    baseline !== null &&
    (baseline !== formSnapshot(skill, name) || (!isEditMode && staged.length > 0));
  // The form and its baseline as last committed, for a callback that awaits: edits made meanwhile count.
  const formNow = useRef({ form: '', baseline: null as string | null });
  useLayoutEffect(() => {
    formNow.current = { form: formSnapshot(skill, name), baseline };
  }, [skill, name, baseline]);
  const requestClose = () => {
    if (saving) return;
    if (dirty) setConfirmDiscard(true);
    else closeEditor();
  };

  // Focus goes to the form's first field once it is shown (Name when creating; after loading when editing).
  useEffect(() => {
    if (!editorOpen || loading) return;
    formRef.current
      ?.querySelector<HTMLElement>('input:not([disabled]), textarea:not([disabled]), [role="tab"]')
      ?.focus();
  }, [editorOpen, loading, editingSkillName]);

  const isValid =
    nameRuleError === undefined &&
    name.trim().length > 0 &&
    skill.description.trim().length > 0 &&
    skill.body.trim().length > 0 &&
    commandProblem(skill, name.trim()) === null;

  const handleSave = useCallback(async () => {
    if (!isValid || saving || isReadOnly) return;
    setSaving(true);
    const session = editorSession.current;
    const stillHere = () => editorSession.current === session && useSkillsStore.getState().editorOpen;
    try {
      const payload: SkillWritePayload = {
        name: isEditMode ? undefined : name.trim(),
        description: skill.description,
        body: skill.body,
        category: skill.category,
        subcategory: skill.subcategory,
        tags: skill.tags,
        license: skill.license,
        compatibility: skill.compatibility,
        allowedTools: skill.allowedTools,
        related: skill.related,
        requires: skill.requires,
        concepts: skill.concepts,
        invocation: skill.invocation,
        arguments: skill.arguments,
      };
      if (isEditMode) {
        await SkillsApi.updateSkill(editingSkillName!, payload, skill.updatedAt);
        toast.success(t('workspace.skills.toasts.updated', { name }));
      } else {
        if (staged.length > 0) {
          setStaged((files) => files.map((f) => (f.error ? { ...f, error: undefined } : f)));
          setUploadProgress(0);
          await SkillsApi.createSkillWithFiles(
            payload,
            staged.map(({ path, file, text }) => ({ path, file, text })),
            setUploadProgress,
          );
        } else {
          await SkillsApi.createSkill(payload);
        }
        toast.success(t('workspace.skills.toasts.created', { name }));
        if (editorPrefill?.candidateId) {
          await SkillsApi.approveCandidate(editorPrefill.candidateId).catch(() => {});
        }
      }
      await refreshCatalog();
      useCommandCatalog.getState().invalidate();
      if (stillHere()) closeEditor();
    } catch (error) {
      const failed = isEditMode ? t('workspace.skills.toasts.updateError') : t('workspace.skills.toasts.createError');
      if (!stillHere()) {
        // The form shows something else now: only say that this save failed.
        toastApiFailure(error, failed);
        return;
      }
      if (isEditMode && isSkillConflictError(error)) {
        toast.warning(t('workspace.skills.toasts.conflict'), {
          description: t('workspace.skills.toasts.conflictDescription'),
          duration: null,
          action: {
            label: t('workspace.skills.toasts.conflictReload'),
            onClick: () => {
              const target = editingSkillName;
              const session = editorSessionRef.current;
              if (!target || shownSkillRef.current !== target) return;
              void SkillsApi.getSkill(target)
                .then((data) => {
                  if (editorSessionRef.current === session && shownSkillRef.current === target) applyLoaded(data);
                })
                .catch((reloadError) => toastApiFailure(reloadError, t('workspace.skills.toasts.loadError')));
            },
          },
        });
        return;
      }
      const refusal = isEditMode ? null : stagedFileRefusal(error);
      if (refusal && staged.some((f) => f.path === refusal.path)) {
        // Nothing was created: the file is marked where it is listed, and the form stays as it is.
        // A 415 says why in the server's words (it names the file); the generic line only when it says nothing.
        const why =
          refusal.status === 415
            ? refusal.message || t('workspace.skills.resources.refused')
            : refusal.status === 413
              ? t('workspace.skills.resources.fileTooLarge', { path: refusal.path })
              : refusal.message || t('workspace.skills.resources.refused');
        setStaged((files) => files.map((f) => (f.path === refusal.path ? { ...f, error: why } : f)));
        setEditorTab('resources');
        toast.error(t('workspace.skills.toasts.fileRefused', { path: refusal.path }));
        return;
      }
      // A refusal that names no file (a taken name, a request over the cap, too many requests, the server's checks
      // of all the files together): the server's words are said here.
      toastApiFailure(error, failed);
    } finally {
      setSaving(false);
      setUploadProgress(null);
    }
  }, [isValid, saving, isReadOnly, isEditMode, name, skill, staged, editingSkillName, editorPrefill, refreshCatalog, closeEditor, setEditorTab, applyLoaded, t]);

  const headerIcon = <MaterialIcon name="psychology" size={20} color="var(--slate-12)" />;

  // The files are sent (Uploading n%), then the server stores them (Creating...).
  const progressText = (step: number): string | null =>
    uploadProgress === null
      ? null
      : uploadProgress >= 1
        ? t('workspace.skills.editorPanel.creating')
        : t('workspace.skills.editorPanel.uploading', { percent: Math.floor((uploadProgress * 100) / step) * step });

  const nameError = touched.name && !name.trim() ? t('form.required') : undefined;
  const descriptionError = touched.description && !skill.description.trim() ? t('form.required') : undefined;

  return (
    <WorkspaceRightPanel
      open={editorOpen}
      // Closing while a save runs would hide what it says back (a refused file is marked where it is listed): it waits.
      onOpenChange={(open) => { if (!open) requestClose(); }}
      closeBlockedReason={saving ? t('workspace.skills.editorPanel.closeWhileSaving') : undefined}
      title={isEditMode ? name : editorPrefill?.candidateId ? t('workspace.skills.editorPanel.reviewTitle') : t('workspace.skills.editorPanel.createTitle')}
      icon={headerIcon}
      hideFooter={isReadOnly}
      primaryLabel={progressText(1) ?? (isEditMode ? t('action.save') : t('action.create'))}
      secondaryLabel={t('action.cancel')}
      // Editing: nothing to save until something changed.
      primaryDisabled={!isValid || (isEditMode && !dirty)}
      primaryLoading={saving}
      onPrimaryClick={handleSave}
      onSecondaryClick={requestClose}
    >
      {/* Said by a screen reader every tenth of the way, not on each progress event. */}
      <VisuallyHidden>
        <span role="status" aria-live="polite" data-testid="skill-save-progress">{progressText(10) ?? ''}</span>
      </VisuallyHidden>
      {loading ? (
        <FormFieldsSkeleton fields={3} label={t('workspace.skills.loading')} />
      ) : (
        <Flex ref={formRef} direction="column" gap="4" style={{ height: '100%', minHeight: 0 }}>
          {isReadOnly && (
            <Flex align="center" gap="2" style={{ padding: 'var(--space-2)', background: 'var(--gray-a2)', borderRadius: 'var(--radius-2)' }}>
              <MaterialIcon name="info" size={16} color="var(--gray-11)" />
              <Text size="1" style={{ color: 'var(--gray-11)' }}>
                {t(isViewer ? 'workspace.skills.sharing.viewerReadOnly' : 'workspace.skills.builtinReadOnly', {
                  author: skill.author || t('workspace.skills.sharing.formerMember'),
                })}
              </Text>
            </Flex>
          )}
          {skill.role === 'editor' && (
            <Flex align="center" gap="2" data-testid="skill-editor-shared-notice" style={{ padding: 'var(--space-2)', background: 'var(--gray-a2)', borderRadius: 'var(--radius-2)' }}>
              <MaterialIcon name="group" size={16} color="var(--gray-11)" />
              <Text size="1" style={{ color: 'var(--gray-11)' }}>
                {t('workspace.skills.sharing.editorNotice', { author: skill.author || t('workspace.skills.sharing.formerMember') })}
              </Text>
            </Flex>
          )}

          {/* Essential fields - always visible at top */}
          {!isEditMode && (
            <FormField label={t('workspace.skills.form.name')} required error={nameError ?? nameRuleError}>
              <FormFieldTextField
                size="2"
                placeholder={t('workspace.skills.form.namePlaceholder')}
                value={name}
                onChange={(e) => {
                  setName(e.target.value.trim());
                  setTouched((f) => ({ ...f, name: true }));
                }}
              />
            </FormField>
          )}

          <FormField
            label={t('workspace.skills.form.description')}
            required={!isReadOnly}
            error={descriptionError}
            // Near the cap the box would just stop taking text: the count says why.
            description={
              !isReadOnly && skill.description.length >= MAX_SKILL_DESCRIPTION_LENGTH - 100
                ? `${skill.description.length} / ${MAX_SKILL_DESCRIPTION_LENGTH}`
                : undefined
            }
          >
            <FormFieldTextArea
              size="2"
              rows={2}
              placeholder={t('workspace.skills.form.descriptionPlaceholder')}
              value={skill.description}
              maxLength={MAX_SKILL_DESCRIPTION_LENGTH}
              onChange={(e) => {
                setSkill((s) => ({ ...s, description: e.target.value }));
                setTouched((f) => ({ ...f, description: true }));
              }}
              disabled={isReadOnly}
              // Dragged taller it would push the instructions editor out of the panel.
              style={{ resize: isReadOnly ? 'none' : 'vertical', maxHeight: 200 }}
            />
          </FormField>

          <Tabs.Root
            value={editorTab}
            onValueChange={(v) => setEditorTab(v as EditorTab)}
            style={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0, overflow: 'hidden' }}
          >
            <AnimatedTabsList style={TAB_LIST_STYLE}>
              <Tabs.Trigger value="content">
                {t('workspace.skills.tabs.content')}
                {!skill.body.trim() && <Text as="span" style={{ color: 'var(--red-a11)', marginLeft: 2 }}>*</Text>}
              </Tabs.Trigger>
              {/* Chat has commands only with the harness; a skill that is one already can still be switched back. */}
              {(harnessOn || skill.invocation.user) && (
                <Tabs.Trigger value="command">{t('workspace.skills.tabs.command')}</Tabs.Trigger>
              )}
              <Tabs.Trigger value="metadata">{t('workspace.skills.tabs.metadata')}</Tabs.Trigger>
              <Tabs.Trigger value="resources">
                {!isEditMode && staged.length > 0
                  ? t('workspace.skills.tabs.resourcesCount', { count: staged.length })
                  : t('workspace.skills.tabs.resources')}
              </Tabs.Trigger>
              {/* A new skill has no history yet. */}
              {isEditMode && <Tabs.Trigger value="versions">{t('workspace.skills.tabs.versions')}</Tabs.Trigger>}
            </AnimatedTabsList>

            <Tabs.Content
              value="content"
              style={{ ...CONTENT_TAB_STYLE, display: editorTab === 'content' ? 'flex' : 'none' }}
            >
              <Flex direction="column" gap="1" style={{ flex: 1, minHeight: 0 }}>
                <Text size="1" style={{ color: 'var(--gray-11)', marginBottom: 4, flexShrink: 0 }}>
                  {t('workspace.skills.editorPanel.bodyHint')}
                </Text>
                <MarkdownEditor
                  value={skill.body}
                  onChange={(body) => setSkill((s) => ({ ...s, body }))}
                  editable={!isReadOnly}
                  placeholder={t('workspace.skills.form.bodyPlaceholder')}
                  minHeight={220}
                />
              </Flex>
            </Tabs.Content>

            <Tabs.Content value="command" style={TAB_CONTENT_STYLE}>
              <SkillCommandTab
                skill={skill}
                name={name.trim()}
                setSkill={setSkill}
                readOnly={isReadOnly}
                isCreate={!isEditMode}
                saved={isEditMode && skill.invocation.user && savedCommand === commandSnapshot(skill)}
                onTry={closeEditor}
              />
            </Tabs.Content>

            <Tabs.Content value="metadata" style={TAB_CONTENT_STYLE}>
              <MetadataTab skill={skill} setSkill={setSkill} readOnly={isReadOnly} />
              {showAvailability && (
                <AvailabilityRow
                  skillName={editingSkillName!}
                  status={skill.status}
                  builtin={skill.source === 'builtin'}
                  onStatusChange={(status, updatedAt) =>
                    setSkill((s) => ({
                      ...s,
                      status,
                      ...(updatedAt !== undefined ? { updatedAt } : {}),
                    }))
                  }
                />
              )}
              {isEditMode && !isReadOnly && !isShared && (
                <DangerZone skillName={editingSkillName!} onDone={async () => { await refreshCatalog(); closeEditor(); }} nestedHost={nestedHost} />
              )}
            </Tabs.Content>

            <Tabs.Content value="resources" style={TAB_CONTENT_STYLE}>
              {isEditMode ? (
                <ResourcesTab
                  skillName={editingSkillName!}
                  resources={skill.resources}
                  fileWarnings={skill.fileWarnings}
                  readOnly={isReadOnly}
                  onRefresh={async () => {
                    // A file change saves a version, which moves the save token on. With no unsaved edits the
                    // form reloads. With some, it takes the new token only while the skill's text on the server is
                    // still the text the form loaded: if someone else saved new text meanwhile, the old token
                    // stays, so the next save gets a 409 and the conflict dialog instead of overwriting their text.
                    const requested = editingSkillName!;
                    const fresh = { ...EMPTY_SKILL, ...(await SkillsApi.getSkill(requested)) };
                    // This callback may have been made for an editor that has moved on since, even before the change
                    // it follows finished: its answer applies only in the session it was made in, still open.
                    const { editorOpen: openNow, editingSkillName: showing } = useSkillsStore.getState();
                    if (editorSession.current !== renderedSession || !openNow || showing !== requested) return;
                    const freshForm = formSnapshot(fresh, fresh.name);
                    // Read after the await: the author may have typed while the skill was fetched.
                    const { form: formAfter, baseline: baselineAfter } = formNow.current;
                    if (formAfter === baselineAfter) {
                      setSkill(fresh);
                      setSavedCommand(commandSnapshot(fresh));
                      setBaseline(freshForm);
                      return;
                    }
                    const unchangedElsewhere = freshForm === baselineAfter;
                    setSkill((s) => ({
                      ...s,
                      resources: fresh.resources,
                      fileWarnings: fresh.fileWarnings,
                      version: fresh.version,
                      ...(unchangedElsewhere ? { updatedAt: fresh.updatedAt } : {}),
                    }));
                  }}
                  nestedHost={nestedHost}
                />
              ) : (
                <StagedResourcesTab
                  skillName={name.trim()}
                  staged={staged}
                  onChange={setStaged}
                  skillMdBytes={utf8Bytes(skill.description) + utf8Bytes(skill.body) + SKILL_MD_OVERHEAD_BYTES}
                  disabled={saving}
                  nestedHost={nestedHost}
                />
              )}
            </Tabs.Content>

            <Tabs.Content value="versions" style={TAB_CONTENT_STYLE}>
              {isEditMode && (
                <VersionsTab
                  skillName={editingSkillName!}
                  readOnly={isViewer}
                  onRolledBack={async () => {
                    const requested = editingSkillName!;
                    const fresh = { ...EMPTY_SKILL, ...(await SkillsApi.getSkill(requested)) };
                    // This callback may have been made for an editor that has moved on since, even before the change
                    // it follows finished: its answer applies only in the session it was made in, still open.
                    const { editorOpen: openNow, editingSkillName: showing } = useSkillsStore.getState();
                    if (editorSession.current !== renderedSession || !openNow || showing !== requested) return;
                    setSkill(fresh);
                    setBaseline(formSnapshot(fresh, name));
                    await refreshCatalog();
                  }}
                  nestedHost={nestedHost}
                />
              )}
            </Tabs.Content>
          </Tabs.Root>
        </Flex>
      )}
      <ConfirmationDialog
        open={confirmDiscard}
        onOpenChange={setConfirmDiscard}
        title={t('workspace.skills.editorPanel.discardTitle')}
        message={t('workspace.skills.editorPanel.discardBody')}
        confirmLabel={t('common.discard')}
        cancelLabel={t('workspace.skills.editorPanel.keepEditing')}
        confirmVariant="danger"
        onConfirm={() => {
          setConfirmDiscard(false);
          closeEditor();
        }}
        container={nestedHost}
      />
    </WorkspaceRightPanel>
  );
}

// ========================================
// Metadata tab
// ========================================

function MetadataTab({
  skill,
  setSkill,
  readOnly,
}: {
  skill: Skill;
  setSkill: React.Dispatch<React.SetStateAction<Skill>>;
  readOnly: boolean;
}) {
  const { t } = useTranslation();
  return (
    <Flex direction="column" gap="4">
      {/* Said once for the tab, not "(optional)" on each of its seven fields. */}
      {!readOnly && <Text size="1" style={{ color: 'var(--gray-11)' }}>{t('workspace.skills.editorPanel.metadataHint')}</Text>}
      <Flex gap="3">
        <Box style={{ flex: 1, minWidth: 0 }}>
          <FormField label={t('workspace.skills.form.category')}>
            <FormFieldTextField
              size="2"
              value={skill.category ?? ''}
              onChange={(e) => setSkill((s) => ({ ...s, category: e.target.value || null }))}
              disabled={readOnly}
            />
          </FormField>
        </Box>
        <Box style={{ flex: 1, minWidth: 0 }}>
          <FormField label={t('workspace.skills.form.subcategory')}>
            <FormFieldTextField
              size="2"
              value={skill.subcategory ?? ''}
              onChange={(e) => setSkill((s) => ({ ...s, subcategory: e.target.value || null }))}
              disabled={readOnly}
            />
          </FormField>
        </Box>
      </Flex>

      <FormField label={t('workspace.skills.form.tags')}>
        <TagInput
          tags={toTagItems(skill.tags)}
          onTagsChange={readOnly ? undefined : (items) => setSkill((s) => ({ ...s, tags: fromTagItems(items) }))}
          placeholder={t('workspace.skills.form.tagsPlaceholder')}
          disabled={readOnly}
          compact
        />
      </FormField>

      <FormField label={t('workspace.skills.form.related')}>
        <TagInput
          tags={toTagItems(skill.related)}
          onTagsChange={readOnly ? undefined : (items) => setSkill((s) => ({ ...s, related: fromTagItems(items) }))}
          placeholder={t('workspace.skills.form.relatedPlaceholder')}
          disabled={readOnly}
          compact
        />
      </FormField>

      <FormField label={t('workspace.skills.form.requires')}>
        <TagInput
          tags={toTagItems(skill.requires)}
          onTagsChange={readOnly ? undefined : (items) => setSkill((s) => ({ ...s, requires: fromTagItems(items) }))}
          placeholder={t('workspace.skills.form.requiresPlaceholder')}
          disabled={readOnly}
          compact
        />
      </FormField>

      <Flex gap="3">
        <Box style={{ flex: 1, minWidth: 0 }}>
          <FormField label={t('workspace.skills.form.license')}>
            <FormFieldTextField
              size="2"
              value={skill.license ?? ''}
              onChange={(e) => setSkill((s) => ({ ...s, license: e.target.value || null }))}
              disabled={readOnly}
            />
          </FormField>
        </Box>
        <Box style={{ flex: 1, minWidth: 0 }}>
          <FormField label={t('workspace.skills.form.compatibility')}>
            <FormFieldTextField
              size="2"
              value={skill.compatibility ?? ''}
              onChange={(e) => setSkill((s) => ({ ...s, compatibility: e.target.value || null }))}
              disabled={readOnly}
            />
          </FormField>
        </Box>
      </Flex>

      {skill.status === 'deprecated' && (
        <Flex align="center" gap="2">
          <Badge color="gray">{t('workspace.skills.status.deprecated')}</Badge>
          {skill.deprecatedReason && <Text size="1" style={{ color: 'var(--gray-11)' }}>{skill.deprecatedReason}</Text>}
          {skill.replacedBy && (
            <Text size="1" style={{ color: 'var(--gray-11)' }}>
              {t('workspace.skills.form.replacedBy_withName', { name: skill.replacedBy })}
            </Text>
          )}
        </Flex>
      )}
    </Flex>
  );
}

// ========================================
// Availability: enable / disable (reversible mute, not deprecate)
// ========================================

function AvailabilityRow({
  skillName,
  status,
  builtin,
  onStatusChange,
}: {
  skillName: string;
  status: SkillStatus;
  builtin: boolean;
  onStatusChange: (status: SkillStatus, updatedAt?: Skill['updatedAt']) => void;
}) {
  const { t } = useTranslation();
  const { updateSkillMetadata } = useSkillsStore();
  const [busy, setBusy] = useState(false);
  const enabled = status !== 'disabled';

  const handleChange = useCallback(
    async (nextEnabled: boolean) => {
      if (busy) return;
      setBusy(true);
      const previousStatus = status;
      const optimisticStatus: SkillStatus = nextEnabled ? 'active' : 'disabled';
      onStatusChange(optimisticStatus);
      updateSkillMetadata(skillName, { status: optimisticStatus });
      try {
        const updated = nextEnabled
          ? await SkillsApi.enableSkill(skillName)
          : await SkillsApi.disableSkill(skillName);
        onStatusChange(updated.status, updated.updatedAt);
        updateSkillMetadata(skillName, updated);
        toast.success(
          nextEnabled
            ? t('workspace.skills.toasts.enabled', { name: skillName })
            : t('workspace.skills.toasts.disabled', { name: skillName })
        );
      } catch (error) {
        onStatusChange(previousStatus);
        updateSkillMetadata(skillName, { status: previousStatus });
        toastApiFailure(error, t('workspace.skills.toasts.toggleError'));
      } finally {
        setBusy(false);
      }
    },
    [busy, status, skillName, onStatusChange, updateSkillMetadata, t]
  );

  return (
    <Box style={{ marginTop: 16, paddingTop: 16, borderTop: '1px solid var(--olive-3)' }}>
      <SettingsRow
        label={t('workspace.skills.availability.label')}
        description={t(
          builtin
            ? 'workspace.skills.availability.descriptionBuiltin'
            : 'workspace.skills.availability.description'
        )}
      >
        <Flex justify="end">
          <Switch aria-label={t('workspace.skills.availability.label')} checked={enabled} onCheckedChange={handleChange} disabled={busy} size="1" style={{ cursor: busy ? 'default' : 'pointer' }} />
        </Flex>
      </SettingsRow>
    </Box>
  );
}

// ========================================
// Danger zone: deprecate / delete
// ========================================

export function DangerZone({
  skillName,
  onDone,
  nestedHost,
}: {
  skillName: string;
  onDone: () => void;
  nestedHost: HTMLElement | null;
}) {
  const { t } = useTranslation();
  const { skills } = useSkillsStore();
  const [showDeprecate, setShowDeprecate] = useState(false);
  const [showDelete, setShowDelete] = useState(false);
  const [reason, setReason] = useState('');
  const [replacedBy, setReplacedBy] = useState('');
  const [usage, setUsage] = useState<SkillUsage | null>(null);
  // Bumped when a delete is refused as in use: the typed name is cleared, so the confirm that unassigns
  // the agents is a fresh one made after the dialog names them, never a second click on the first.
  const [confirmRound, setConfirmRound] = useState(0);
  const [busy, setBusy] = useState(false);

  const otherSkills = skills.filter((s) => s.name !== skillName);
  const hiddenLabel = useCallback(
    (count: number) => t('workspace.skills.dangerZone.notVisibleCount', { count }),
    [t],
  );

  const handleDeprecate = useCallback(async () => {
    if (!reason.trim() || busy) return;
    setBusy(true);
    try {
      await SkillsApi.deprecateSkill(skillName, reason.trim(), replacedBy || null);
      toast.success(t('workspace.skills.toasts.deprecated', { name: skillName }));
      setShowDeprecate(false);
      onDone();
    } catch (error) {
      toastApiFailure(error, t('workspace.skills.toasts.deprecateError'));
    } finally {
      setBusy(false);
    }
  }, [reason, replacedBy, busy, skillName, onDone, t]);

  // Bumped when the dialog opens and when a refusal supplies the usage: a usage read that settles
  // after either is stale and must not replace (or erase) what the refusal said.
  const usageGenerationRef = useRef(0);

  const openDelete = useCallback(async () => {
    setShowDelete(true);
    const generation = ++usageGenerationRef.current;
    let read: SkillUsage | null;
    try {
      read = await SkillsApi.getUsage(skillName);
    } catch {
      read = null;
    }
    if (usageGenerationRef.current === generation) setUsage(read);
  }, [skillName]);

  const handleDelete = useCallback(async () => {
    if (busy) return;
    setBusy(true);
    try {
      const detach = isAssignedToAgents(usage);
      await SkillsApi.deleteSkill(skillName, detach);
      toast.success(t('workspace.skills.toasts.deleted', { name: skillName }));
      setShowDelete(false);
      onDone();
    } catch (error) {
      const inUse = skillInUseOf(error);
      if (!inUse) {
        toastApiFailure(error, t('workspace.skills.toasts.deleteError'));
        return;
      }
      // Someone assigned or required it since the dialog opened: the dialog now shows who, and a
      // second confirm unassigns it from those agents (a skill another skill requires stays refused).
      usageGenerationRef.current += 1;
      setUsage(inUse);
      setConfirmRound((round) => round + 1);
      toast.error(t('workspace.skills.toasts.deleteError'), {
        description: isRequiredByOtherSkills(inUse)
          ? t('workspace.skills.dangerZone.requiredBy', {
              names: namesWithHidden(inUse.requiredBySkills, inUse.otherSkillCount, hiddenLabel),
            })
          : t('workspace.skills.toasts.deleteInUse', {
              names: namesWithHidden(inUse.usedByAgents.map((a) => a.name), inUse.otherAgentCount, hiddenLabel),
            }),
        showCloseButton: true,
      });
    } finally {
      setBusy(false);
    }
  }, [busy, usage, skillName, onDone, hiddenLabel, t]);

  const requiredByOthers = isRequiredByOtherSkills(usage);

  return (
    <Flex direction="column" gap="2" style={{ marginTop: 24, paddingTop: 16, borderTop: '1px solid var(--olive-3)' }}>
      <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>{t('workspace.skills.dangerZone.title')}</Text>
      <Flex gap="2">
        <Button variant="outline" color="amber" size="2" onClick={() => setShowDeprecate(true)} style={{ cursor: 'pointer' }}>
          <MaterialIcon name="archive" size={16} color="var(--amber-a11)" />
          {t('workspace.skills.dangerZone.deprecate')}
        </Button>
        <Button variant="outline" color="red" size="2" onClick={openDelete} style={{ cursor: 'pointer' }}>
          <MaterialIcon name="delete" size={16} color="var(--red-a11)" />
          {t('workspace.skills.dangerZone.delete')}
        </Button>
      </Flex>

      <ConfirmationDialog
        open={showDeprecate}
        onOpenChange={setShowDeprecate}
        title={t('workspace.skills.dangerZone.deprecateTitle', { name: skillName })}
        confirmLabel={t('workspace.skills.dangerZone.deprecate')}
        confirmVariant="danger"
        isLoading={busy}
        onConfirm={handleDeprecate}
        container={nestedHost}
        message={
          <Flex direction="column" gap="3">
            <FormField label={t('workspace.skills.form.deprecateReason')} required>
              <FormFieldTextArea size="2" rows={2} value={reason} onChange={(e) => setReason(e.target.value)} />
            </FormField>
            <FormField label={t('workspace.skills.form.replacedBy')} optional>
              <Select.Root value={replacedBy || '__none__'} onValueChange={(v) => setReplacedBy(v === '__none__' ? '' : v)}>
                <FormFieldSelectTrigger style={{ width: '100%' }} />
                <Select.Content>
                  <Select.Item value="__none__">{t('workspace.skills.form.noReplacement')}</Select.Item>
                  {otherSkills.map((s) => (
                    <Select.Item key={s.name} value={s.name}>{s.name}</Select.Item>
                  ))}
                </Select.Content>
              </Select.Root>
            </FormField>
          </Flex>
        }
      />

      {requiredByOthers ? (
        <ConfirmationDialog
          open={showDelete}
          onOpenChange={setShowDelete}
          title={t('workspace.skills.dangerZone.cannotDeleteTitle')}
          confirmLabel=""
          hideConfirm
          onConfirm={() => {}}
          container={nestedHost}
          message={
            <Text size="2">
              {t('workspace.skills.dangerZone.requiredBy', {
                names: namesWithHidden(usage?.requiredBySkills ?? [], usage?.otherSkillCount, hiddenLabel),
              })}
            </Text>
          }
        />
      ) : (
        <DestructiveTypedConfirmationDialog
          key={confirmRound}
          open={showDelete}
          onOpenChange={setShowDelete}
          heading={t('workspace.skills.dangerZone.deleteTitle', { name: skillName })}
          body={
            <>
              <Text size="2" style={{ color: 'var(--slate-12)', lineHeight: '20px' }}>
                {t('workspace.skills.dangerZone.deleteBody')}
              </Text>
              {usage && isAssignedToAgents(usage) && (
                <Text size="2" style={{ color: 'var(--amber-a11)', lineHeight: '20px' }}>
                  {t('workspace.skills.dangerZone.usedByAgents', {
                    names: namesWithHidden(usage.usedByAgents.map((a) => a.name), usage.otherAgentCount, hiddenLabel),
                  })}
                </Text>
              )}
            </>
          }
          confirmationKeyword={skillName}
          confirmInputLabel={t('workspace.skills.form.typeNameToConfirm', { name: skillName })}
          primaryButtonText={t('workspace.skills.dangerZone.delete')}
          cancelLabel={t('action.cancel')}
          onConfirm={handleDelete}
          isLoading={busy}
          container={nestedHost}
        />
      )}
    </Flex>
  );
}

// ========================================
// Resources tab
// ========================================

/** Saves ``blob`` as a file named after the last part of ``path``. */
function saveBlob(blob: Blob, path: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = path.split('/').pop() || path;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

/** Files a skill may hold that are not text: downloaded, never shown. */
const BINARY_EXTENSIONS = new Set([
  'pptx', 'potx', 'docx', 'dotx', 'xlsx', 'xltx', 'pdf', 'png', 'jpg', 'jpeg', 'gif', 'webp',
  'ttf', 'otf', 'woff', 'woff2', 'bin',
]);
export const isBinaryResource = (path: string): boolean => {
  const name = path.split('/').pop() ?? '';
  const dot = name.lastIndexOf('.');
  return dot > 0 && BINARY_EXTENSIONS.has(name.slice(dot + 1).toLowerCase());
};

/** How much of a text file the preview shows. */
export const PREVIEW_MAX_CHARS = 200 * 1024;

/** A read-only look at a text: a file of the skill, or an earlier version's instructions. */
function TextViewer({
  title,
  text,
  onClose,
  nestedHost,
}: {
  title: string;
  /** null while it loads. */
  text: string | null;
  onClose: () => void;
  nestedHost: HTMLElement | null;
}) {
  const { t } = useTranslation();
  const cut = text !== null && text.length > PREVIEW_MAX_CHARS;
  return (
    <ConfirmationDialog
      open
      onOpenChange={(open) => !open && onClose()}
      title={title}
      confirmLabel=""
      hideConfirm
      onConfirm={() => {}}
      container={nestedHost}
      message={
        text === null ? (
          <ListSkeleton variant="text" count={6} statusLabel={t('workspace.skills.loading')} />
        ) : (
          <Flex direction="column" gap="2">
            {cut && <Text size="1" style={{ color: 'var(--gray-11)' }}>{t('workspace.skills.resources.previewCut')}</Text>}
            <pre
              data-testid="skill-text-viewer"
              style={{
                margin: 0,
                maxHeight: '60vh',
                overflow: 'auto',
                whiteSpace: 'pre-wrap',
                overflowWrap: 'anywhere',
                fontFamily: 'monospace',
                fontSize: 12,
                padding: 'var(--space-2)',
                background: 'var(--gray-a2)',
                borderRadius: 'var(--radius-2)',
              }}
            >
              {cut ? text.slice(0, PREVIEW_MAX_CHARS) : text}
            </pre>
          </Flex>
        )
      }
    />
  );
}

export function ResourcesTab({
  skillName,
  resources,
  fileWarnings,
  readOnly,
  onRefresh,
  nestedHost = null,
}: {
  skillName: string;
  resources: Record<string, string[]>;
  /** The warning stored with each file that has one, by path: shown in the list and asked about before a download. */
  fileWarnings?: Record<string, string>;
  readOnly: boolean;
  onRefresh: () => Promise<void>;
  nestedHost?: HTMLElement | null;
}) {
  const { t } = useTranslation();
  const [newPath, setNewPath] = useState('');
  const [newContent, setNewContent] = useState('');
  const [busy, setBusy] = useState(false);
  // An existing file the "Add" form would write over: asked first, since a template or any other file is replaced.
  const [replacing, setReplacing] = useState<string | null>(null);
  // A file to remove once confirmed, and a text file shown read-only (text null while it loads).
  const [removing, setRemoving] = useState<string | null>(null);
  const [viewing, setViewing] = useState<{ path: string; text: string | null } | null>(null);
  // A file with a warning, downloaded only once the warning was read and confirmed.
  const [warnedDownload, setWarnedDownload] = useState<string | null>(null);
  const allPaths = Object.values(asRecord(resources)).flat();
  const warningOf = (path: string): string | null => {
    const warning = asRecord(fileWarnings)[path];
    return typeof warning === 'string' && warning ? warning : null;
  };

  const write = useCallback(async (path: string) => {
    const replaced = allPaths.includes(path);
    setBusy(true);
    try {
      await SkillsApi.writeResource(skillName, path, newContent);
      setNewPath('');
      setNewContent('');
      setReplacing(null);
      await onRefresh();
      toast.success(
        replaced
          ? t('workspace.skills.toasts.resourceReplaced', { path })
          : t('workspace.skills.toasts.resourceAdded'),
      );
    } catch (error) {
      toastApiFailure(error, t('workspace.skills.toasts.resourceError'));
    } finally {
      setBusy(false);
    }
  }, [allPaths, newContent, skillName, onRefresh, t]);

  const handleAdd = useCallback(async () => {
    const path = newPath.trim();
    if (!path || busy) return;
    if (allPaths.includes(path)) {
      setReplacing(path);
      return;
    }
    await write(path);
  }, [newPath, busy, allPaths, write]);

  const handleRemove = useCallback(async (path: string) => {
    setBusy(true);
    try {
      await SkillsApi.removeResource(skillName, path);
      setRemoving(null);
      toast.success(t('workspace.skills.toasts.resourceRemoved', { path }));
      await onRefresh();
    } catch (error) {
      toastApiFailure(error, t('workspace.skills.toasts.resourceError'));
    } finally {
      setBusy(false);
    }
  }, [skillName, onRefresh, t]);

  const handleView = useCallback(async (path: string) => {
    setViewing({ path, text: null });
    try {
      const text = await SkillsApi.getResource(skillName, path);
      setViewing((v) => (v?.path === path ? { path, text } : v));
    } catch (error) {
      setViewing(null);
      toastApiFailure(error, t('workspace.skills.resources.previewError'));
    }
  }, [skillName, t]);

  const handleDownload = useCallback(async (path: string) => {
    try {
      saveBlob(await SkillsApi.downloadResource(skillName, path), path);
    } catch (error) {
      toastApiFailure(error, t('workspace.skills.resources.downloadError'));
    }
  }, [skillName, t]);

  return (
    <Flex direction="column" gap="3">
      {allPaths.length === 0 ? (
        <Text size="2" style={{ color: 'var(--gray-11)' }}>{t('workspace.skills.resources.empty')}</Text>
      ) : (
        <Flex direction="column" gap="1">
          {allPaths.map((path) => (
            <Flex key={path} align="center" justify="between" style={{ padding: '6px 10px', border: '1px solid var(--olive-3)', borderRadius: 'var(--radius-2)' }}>
              <Flex align="center" gap="2" style={{ minWidth: 0 }} wrap="wrap">
                <MaterialIcon name="description" size={14} color="var(--gray-11)" />
                {isBinaryResource(path) ? (
                  <Text size="1" style={{ color: 'var(--slate-12)', fontFamily: 'monospace', overflowWrap: 'anywhere' }}>{path}</Text>
                ) : (
                  <Button
                    aria-label={t('workspace.skills.resources.view', { path })}
                    variant="ghost"
                    color="gray"
                    size="1"
                    onClick={() => handleView(path)}
                    style={{ cursor: 'pointer', fontFamily: 'monospace', color: 'var(--slate-12)', overflowWrap: 'anywhere', textAlign: 'left' }}
                  >
                    {path}
                  </Button>
                )}
                {warningOf(path) && (
                  <Text size="1" style={{ color: 'var(--amber-a11)', overflowWrap: 'anywhere' }}>⚠ {warningOf(path)}</Text>
                )}
              </Flex>
              <Flex align="center" gap="1">
                <Button
                  aria-label={t('workspace.skills.resources.download', { path })}
                  variant="ghost"
                  color="gray"
                  size="1"
                  onClick={() => (warningOf(path) ? setWarnedDownload(path) : handleDownload(path))}
                  style={{ cursor: 'pointer' }}
                >
                  <MaterialIcon name="download" size={14} color="var(--gray-11)" />
                </Button>
                {!readOnly && (
                  <Button aria-label={t('workspace.skills.resources.remove', { path })} variant="ghost" color="red" size="1" onClick={() => setRemoving(path)} disabled={busy} style={{ cursor: 'pointer' }}>
                    <MaterialIcon name="close" size={14} color="var(--red-a11)" />
                  </Button>
                )}
              </Flex>
            </Flex>
          ))}
        </Flex>
      )}

      {!readOnly && (
        <Flex direction="column" gap="2" style={{ marginTop: 8, paddingTop: 12, borderTop: '1px solid var(--olive-3)' }}>
          <SkillFileUpload skillName={skillName} existingPaths={allPaths} disabled={busy} onUploaded={onRefresh} />
          <Text size="2" weight="medium" style={{ color: 'var(--slate-12)', marginTop: 8 }}>{t('workspace.skills.resources.addNew')}</Text>
          <FormField label={t('workspace.skills.resources.path')}>
            <FormFieldTextField size="2" placeholder="references/notes.md" value={newPath} onChange={(e) => setNewPath(e.target.value)} />
          </FormField>
          <FormField label={t('workspace.skills.resources.content')}>
            <FormFieldTextArea size="2" rows={4} value={newContent} onChange={(e) => setNewContent(e.target.value)} />
          </FormField>
          <LoadingButton variant="solid" size="2" onClick={handleAdd} disabled={!newPath.trim()} loading={busy} style={{ alignSelf: 'flex-start' }}>
            {t('workspace.skills.resources.addNew')}
          </LoadingButton>
        </Flex>
      )}

      <ConfirmationDialog
        open={replacing !== null}
        onOpenChange={(open) => !open && setReplacing(null)}
        title={t('workspace.skills.resources.replaceTitle', { path: replacing })}
        message={t('workspace.skills.resources.replaceBody', { path: replacing })}
        confirmLabel={t('action.replace')}
        confirmVariant="danger"
        isLoading={busy}
        onConfirm={() => (replacing ? write(replacing) : undefined)}
        container={nestedHost}
      />

      <ConfirmationDialog
        open={removing !== null}
        onOpenChange={(open) => !open && setRemoving(null)}
        title={t('workspace.skills.resources.removeTitle', { path: removing })}
        message={t('workspace.skills.resources.removeBody', { path: removing })}
        confirmLabel={t('action.delete')}
        confirmVariant="danger"
        isLoading={busy}
        onConfirm={() => (removing ? handleRemove(removing) : undefined)}
        container={nestedHost}
      />

      <ConfirmationDialog
        open={warnedDownload !== null}
        onOpenChange={(open) => !open && setWarnedDownload(null)}
        title={t('workspace.skills.resources.downloadWarnTitle', { path: warnedDownload })}
        message={warnedDownload ? warningOf(warnedDownload) : ''}
        confirmLabel={t('workspace.skills.resources.downloadAnyway')}
        onConfirm={() => {
          const path = warnedDownload;
          setWarnedDownload(null);
          if (path) void handleDownload(path);
        }}
        container={nestedHost}
      />

      {viewing && (
        <TextViewer title={viewing.path} text={viewing.text} onClose={() => setViewing(null)} nestedHost={nestedHost} />
      )}
    </Flex>
  );
}

/**
 * The Resources tab of the "New skill" form: files are staged here and sent with Create, in one request. Each is
 * checked as it is added (path, size, count and the skill's total); one at a path already staged is asked about.
 */
export function StagedResourcesTab({
  skillName,
  staged,
  onChange,
  skillMdBytes,
  disabled = false,
  nestedHost = null,
}: {
  skillName: string;
  staged: StagedFile[];
  onChange: (files: StagedFile[]) => void;
  /** About what SKILL.md will take of the skill's total. */
  skillMdBytes: number;
  disabled?: boolean;
  nestedHost?: HTMLElement | null;
}) {
  const { t } = useTranslation();
  const [newPath, setNewPath] = useState('');
  const [newContent, setNewContent] = useState('');
  const [problem, setProblem] = useState<string | null>(null);
  // Files that would replace a staged one, asked about one at a time.
  const [replacing, setReplacing] = useState<StagedFile[]>([]);
  const paths = staged.map((f) => f.path);

  /** Stages what passes every check; any refusal is said once, naming the file. False when nothing was taken. */
  const stage = useCallback((incoming: StagedFile[]): boolean => {
    // The same path twice in one pick: the later file wins.
    const batch = [...new Map(incoming.map((f) => [f.path, f])).values()];
    for (const f of batch) {
      const pathKey = stagedPathProblem(f.path);
      if (pathKey) {
        setProblem(t(pathKey, { path: f.path }));
        return false;
      }
      if (f.size > STAGED_FILE_MAX_BYTES) {
        setProblem(t('workspace.skills.resources.fileTooLarge', { path: f.path }));
        return false;
      }
    }
    const isStaged = (f: StagedFile) => staged.some((s) => s.path === f.path);
    // Two paths the skill would hold as one file (case or Unicode form apart) are refused by the server: say so now.
    const taken = new Map(staged.map((s) => [stagedPathAlias(s.path), s.path]));
    for (const f of batch) {
      const other = taken.get(stagedPathAlias(f.path));
      if (other !== undefined && other !== f.path) {
        setProblem(t('workspace.skills.resources.pathAlias', { path: f.path, other }));
        return false;
      }
      taken.set(stagedPathAlias(f.path), f.path);
    }
    const fresh = batch.filter((f) => !isStaged(f));
    const next = [...staged, ...fresh];
    if (next.length > STAGED_MAX_FILES) {
      setProblem(t('workspace.skills.resources.tooManyFiles', { max: STAGED_MAX_FILES }));
      return false;
    }
    if (stagedBytes(next, skillMdBytes) > STAGED_TOTAL_MAX_BYTES) {
      setProblem(t('workspace.skills.resources.totalTooLarge'));
      return false;
    }
    setProblem(null);
    if (fresh.length > 0) onChange(next);
    const replacements = batch.filter(isStaged);
    if (replacements.length > 0) setReplacing((queue) => [...queue, ...replacements]);
    return true;
  }, [staged, skillMdBytes, onChange, t]);

  const confirmReplace = useCallback(() => {
    const [file, ...rest] = replacing;
    setReplacing(rest);
    if (!file) return;
    const next = staged.map((f) => (f.path === file.path ? file : f));
    if (stagedBytes(next, skillMdBytes) > STAGED_TOTAL_MAX_BYTES) {
      setProblem(t('workspace.skills.resources.totalTooLarge'));
      return;
    }
    onChange(next);
  }, [replacing, staged, skillMdBytes, onChange, t]);

  const addText = useCallback(() => {
    const path = stagedPath(newPath.trim());
    if (!path) return;
    if (stage([{ path, text: newContent, size: utf8Bytes(newContent) }])) {
      setNewPath('');
      setNewContent('');
    }
  }, [newPath, newContent, stage]);

  const remove = useCallback((path: string) => {
    setProblem(null);
    onChange(staged.filter((f) => f.path !== path));
  }, [staged, onChange]);

  const stageUploads = useCallback((files: File[]) => {
    // Under `assets/`, where an upload to a saved skill puts the same file.
    stage(files.map((file) => ({ path: stagedPath(`assets/${file.name}`), file, size: file.size })));
  }, [stage]);

  const pending = replacing[0]?.path ?? null;

  return (
    <Flex direction="column" gap="3">
      <Text size="1" style={{ color: 'var(--gray-11)' }}>{t('workspace.skills.resources.stagedHint')}</Text>
      {staged.length === 0 ? (
        <Text size="2" style={{ color: 'var(--gray-11)' }}>{t('workspace.skills.resources.empty')}</Text>
      ) : (
        <Flex direction="column" gap="1" role="list">
          {staged.map((f) => (
            <Flex
              key={f.path}
              role="listitem"
              direction="column"
              gap="1"
              style={{ padding: '6px 10px', border: `1px solid ${f.error ? 'var(--red-a7)' : 'var(--olive-3)'}`, borderRadius: 'var(--radius-2)' }}
            >
              <Flex align="center" justify="between" gap="2">
                <Flex align="center" gap="2" style={{ minWidth: 0 }}>
                  <MaterialIcon name={f.file ? 'attach_file' : 'description'} size={14} color="var(--gray-11)" />
                  <Text size="1" style={{ color: 'var(--slate-12)', fontFamily: 'monospace', overflowWrap: 'anywhere' }}>{f.path}</Text>
                  <Text size="1" style={{ color: 'var(--gray-11)', flexShrink: 0 }}>{sizeLabel(f.size)}</Text>
                </Flex>
                <Button aria-label={t('workspace.skills.resources.remove', { path: f.path })} variant="ghost" color="red" size="1" onClick={() => remove(f.path)} disabled={disabled} style={{ cursor: 'pointer' }}>
                  <MaterialIcon name="close" size={14} color="var(--red-a11)" />
                </Button>
              </Flex>
              {f.error && <Text size="1" role="alert" style={{ color: 'var(--red-a11)' }}>{f.error}</Text>}
            </Flex>
          ))}
        </Flex>
      )}

      {problem && <Text size="1" role="alert" style={{ color: 'var(--red-a11)' }}>{problem}</Text>}

      <Flex direction="column" gap="2" style={{ marginTop: 8, paddingTop: 12, borderTop: '1px solid var(--olive-3)' }}>
        <SkillFileUpload
          skillName={skillName}
          existingPaths={paths}
          disabled={disabled}
          onUploaded={async () => undefined}
          onStage={stageUploads}
        />
        <Text size="2" weight="medium" style={{ color: 'var(--slate-12)', marginTop: 8 }}>{t('workspace.skills.resources.addText')}</Text>
        <FormField label={t('workspace.skills.resources.path')}>
          <FormFieldTextField size="2" placeholder="references/notes.md" value={newPath} onChange={(e) => setNewPath(e.target.value)} />
        </FormField>
        <FormField label={t('workspace.skills.resources.content')}>
          <FormFieldTextArea size="2" rows={4} value={newContent} onChange={(e) => setNewContent(e.target.value)} />
        </FormField>
        <Button variant="solid" size="2" onClick={addText} disabled={disabled || !newPath.trim()} style={{ alignSelf: 'flex-start', cursor: 'pointer' }}>
          {t('workspace.skills.resources.addText')}
        </Button>
      </Flex>

      <ConfirmationDialog
        open={pending !== null}
        onOpenChange={(open) => !open && setReplacing((queue) => queue.slice(1))}
        title={t('workspace.skills.resources.replaceTitle', { path: pending })}
        message={t('workspace.skills.resources.replaceStagedBody', { path: pending })}
        confirmLabel={t('action.replace')}
        confirmVariant="danger"
        onConfirm={confirmReplace}
        container={nestedHost}
      />
    </Flex>
  );
}

// ========================================
// Versions tab
// ========================================

/** When a version was saved, as the local date and time; '' when unknown. Seconds or milliseconds since the epoch, as a number or as digits, or an ISO string. */
export function versionWhen(at: string | number | null): string {
  if (at === null || at === '') return '';
  const epoch = typeof at === 'number' || /^\d+$/.test(at) ? Number(at) : null;
  const date = new Date(epoch === null ? at : epoch < 1e12 ? epoch * 1000 : epoch);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(appLocale(), { dateStyle: 'medium', timeStyle: 'short' });
}

function VersionsTab({
  skillName,
  onRolledBack,
  nestedHost,
  readOnly = false,
}: {
  skillName: string;
  /** A viewer sees the history but cannot roll back. */
  readOnly?: boolean;
  onRolledBack: () => Promise<void>;
  nestedHost: HTMLElement | null;
}) {
  const { t } = useTranslation();
  const [versions, setVersions] = useState<SkillVersionSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [rollbackTarget, setRollbackTarget] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // An earlier version's instructions, shown read-only (body null while it loads).
  const [viewing, setViewing] = useState<{ version: string; body: string | null } | null>(null);

  const handleView = useCallback(async (version: string) => {
    setViewing({ version, body: null });
    try {
      const { body } = await SkillsApi.getVersion(skillName, version);
      setViewing((v) => (v?.version === version ? { version, body: body ?? '' } : v));
    } catch (error) {
      setViewing(null);
      toastApiFailure(error, t('workspace.skills.versions.viewError'));
    }
  }, [skillName, t]);

  useEffect(() => {
    setLoading(true);
    SkillsApi.listVersions(skillName)
      .then(setVersions)
      .catch(() => setVersions([]))
      .finally(() => setLoading(false));
  }, [skillName]);

  const handleRollback = useCallback(async () => {
    if (!rollbackTarget || busy) return;
    setBusy(true);
    try {
      await SkillsApi.rollback(skillName, rollbackTarget);
      toast.success(t('workspace.skills.toasts.rolledBack', { version: rollbackTarget }));
      setRollbackTarget(null);
      await onRolledBack();
      setVersions(await SkillsApi.listVersions(skillName));
    } catch (error) {
      toastApiFailure(error, t('workspace.skills.toasts.rollbackError'));
    } finally {
      setBusy(false);
    }
  }, [rollbackTarget, busy, skillName, onRolledBack, t]);

  if (loading) {
    return <ListSkeleton variant="two-line" count={3} statusLabel={t('workspace.skills.loading')} />;
  }

  if (versions.length === 0) {
    return <Text size="2" style={{ color: 'var(--gray-11)' }}>{t('workspace.skills.versions.empty')}</Text>;
  }

  return (
    <Flex direction="column" gap="0">
      {versions.map((v, idx) => (
        <Flex
          key={`${v.version}-${idx}`}
          align="center"
          justify="between"
          gap="2"
          style={{ padding: '10px 0', borderBottom: idx < versions.length - 1 ? '1px solid var(--olive-3)' : 'none' }}
        >
          <Flex direction="column" gap="0">
            <Flex align="center" gap="2">
              <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>v{v.version}</Text>
              {(v.current ?? idx === 0) && <Badge color="green" size="1">{t('workspace.skills.versions.current')}</Badge>}
            </Flex>
            {v.summary && <Text size="1" style={{ color: 'var(--gray-11)' }}>{v.summary}</Text>}
            <Text size="1" style={{ color: 'var(--gray-11)' }}>
              {[v.updatedByName ? t('workspace.skills.versions.updatedBy', { who: v.updatedByName }) : '', versionWhen(v.createdAt)]
                .filter(Boolean)
                .join(' · ')}
            </Text>
          </Flex>
          <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
            {/* The current version is the skill open in the editor. */}
            {!(v.current ?? idx === 0) && (
              <Button
                variant="ghost"
                color="gray"
                size="1"
                aria-label={t('workspace.skills.versions.viewLabel', { version: v.version })}
                onClick={() => handleView(v.version)}
                style={{ cursor: 'pointer' }}
              >
                {t('workspace.skills.versions.view')}
              </Button>
            )}
            {!readOnly && !(v.current ?? idx === 0) && (
              <Button variant="outline" color="gray" size="1" onClick={() => setRollbackTarget(v.version)} style={{ cursor: 'pointer' }}>
                {t('workspace.skills.versions.rollback')}
              </Button>
            )}
          </Flex>
        </Flex>
      ))}

      <ConfirmationDialog
        open={!!rollbackTarget}
        onOpenChange={(open) => !open && setRollbackTarget(null)}
        title={t('workspace.skills.versions.rollbackTitle', { version: rollbackTarget })}
        message={t('workspace.skills.versions.rollbackBody', { version: rollbackTarget })}
        confirmLabel={t('workspace.skills.versions.rollback')}
        confirmVariant="danger"
        isLoading={busy}
        onConfirm={handleRollback}
        container={nestedHost}
      />

      {viewing && (
        <TextViewer
          title={t('workspace.skills.versions.viewTitle', { version: viewing.version })}
          text={viewing.body}
          onClose={() => setViewing(null)}
          nestedHost={nestedHost}
        />
      )}
    </Flex>
  );
}
