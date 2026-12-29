'use client';

import { useEffect, useRef, useState } from 'react';
import { Box, Flex, Text, TextArea } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { Notice } from '@/app/components/ui/notice';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { toast } from '@/lib/store/toast-store';
import { FeedbackApi } from '../api';
import {
  ALLOWED_ATTACHMENT_EXTENSIONS,
  ATTACHMENT_ACCEPT,
  fileExtension,
  MAX_ATTACHMENT_BYTES,
  MAX_ATTACHMENTS,
  MAX_ATTACHMENTS_TOTAL_BYTES,
} from '../attachment-rules';
import { useFeedbackDialogStore } from '../store';
import { useSupportDialogStore } from '../../support/store';
import { SupportApi } from '../../support/api';
import { useEmailApp, type MailDraft } from '../../support/components/result-step';
import { SmtpNotice } from '../../support/components/smtp-notice';
import type { SupportContext } from '../../support/types';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { MAIL_DETAILS_SEPARATOR } from '../../support/utils';
import type { FeedbackKind } from '../types';

const MIN_DESCRIPTION = 10;
const MAX_DESCRIPTION = 5000;

const KINDS: { value: FeedbackKind; icon: string; label: string }[] = [
  { value: 'issue', icon: 'chat_bubble', label: 'feedback.kindIssue' },
  { value: 'feedback', icon: 'lightbulb', label: 'feedback.kindFeedback' },
];

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function fileIcon(name: string): string {
  const ext = fileExtension(name);
  if (['jpg', 'jpeg', 'png', 'webp', 'gif'].includes(ext)) return 'image';
  if (ext === 'pdf') return 'picture_as_pdf';
  if (ext === 'csv') return 'table_chart';
  return 'description';
}

export function SendFeedbackDialog() {
  const { t } = useTranslation();
  const isOpen = useFeedbackDialogStore((s) => s.isOpen);
  const close = useFeedbackDialogStore((s) => s.close);
  const openSupport = useSupportDialogStore((s) => s.open);
  const inputRef = useRef<HTMLInputElement>(null);

  const [kind, setKind] = useState<FeedbackKind>('issue');
  const [description, setDescription] = useState('');
  const [files, setFiles] = useState<File[]>([]);
  const [error, setError] = useState<string | undefined>();
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const [mail, setMail] = useState<MailDraft | null>(null);
  const [context, setContext] = useState<SupportContext | null>(null);
  const isAdmin = useUserStore(selectIsAdmin) === true;

  // Learn whether email is set up, so the form can say so before the person writes anything.
  useEffect(() => {
    if (!isOpen) return;
    // Until this opening's answer arrives the state is unknown, so a stale one cannot skip the send.
    setContext(null);
    const controller = new AbortController();
    SupportApi.getContext(controller.signal)
      .then(setContext)
      .catch(() => setContext(null));
    return () => controller.abort();
  }, [isOpen]);

  const reset = () => {
    setKind('issue');
    setDescription('');
    setFiles([]);
    setError(undefined);
    setIsSubmitting(false);
    setIsDragging(false);
    setMail(null);
  };

  const handleClose = () => {
    if (isSubmitting) return;
    close();
    reset();
  };

  const addFiles = (incoming: FileList | File[] | null) => {
    if (!incoming) return;
    const next = [...files];
    for (const file of Array.from(incoming)) {
      const ext = fileExtension(file.name);
      if (!ALLOWED_ATTACHMENT_EXTENSIONS.has(ext)) {
        setError(t('feedback.invalidType'));
        continue;
      }
      if (file.size > MAX_ATTACHMENT_BYTES) {
        setError(t('feedback.fileTooLarge'));
        continue;
      }
      if (next.length >= MAX_ATTACHMENTS) {
        setError(t('feedback.tooManyFiles'));
        break;
      }
      if (next.reduce((sum, kept) => sum + kept.size, file.size) > MAX_ATTACHMENTS_TOTAL_BYTES) {
        setError(t('feedback.filesTotalTooLarge'));
        continue;
      }
      next.push(file);
    }
    setFiles(next);
    if (inputRef.current) {
      inputRef.current.value = '';
    }
  };

  // Without SMTP (or when the send fails) the person sends it from their own mail app, as Contact support does.
  const showEmailInstead = async (text: string) => {
    const known = context ?? (await SupportApi.getContext().catch(() => null));
    // No address to write to: keep the form and its text instead of showing an email with nobody to send it to.
    if (!known?.supportEmail) {
      setError(t('feedback.submitError'));
      return;
    }
    const label = kind === 'issue' ? t('feedback.kindIssue') : t('feedback.kindFeedback');
    const workspace = known.workspaceName ? ` ${known.workspaceName}` : '';
    setMail({
      to: known.supportEmail,
      subject: `[${t('feedback.title')} · ${label}]${workspace}`,
      body: `${text}${MAIL_DETAILS_SEPARATOR}${label}`,
    });
  };

  const handleSubmit = async () => {
    const trimmed = description.trim();
    if (trimmed.length < MIN_DESCRIPTION) {
      setError(t('feedback.descriptionTooShort'));
      return;
    }

    setIsSubmitting(true);
    setError(undefined);
    try {
      if (context && !context.smtpConfigured) {
        await showEmailInstead(trimmed);
        return;
      }
      const { outcome } = await FeedbackApi.submit({ kind, description: trimmed, files });
      // Nothing is stored, so feedback that did not go out is lost unless the person sends it again.
      if (outcome !== 'sent' && outcome !== 'pending') {
        await showEmailInstead(trimmed);
        return;
      }
      if (outcome === 'pending') {
        // The mail server is slow: the email may still arrive, so this is not "received" yet.
        toast.warning(t('support.result.pendingTitle'), {
          description: t('feedback.pending', { email: context?.supportEmail ?? '' }),
        });
      } else {
        toast.success(t('feedback.success'));
      }
      close();
      reset();
    } catch {
      await showEmailInstead(trimmed);
    } finally {
      setIsSubmitting(false);
    }
  };

  const trimmedLength = description.trim().length;
  const canSubmit = trimmedLength >= MIN_DESCRIPTION && !isSubmitting;

  const emailApp = useEmailApp(mail, files.length, handleClose);
  const canAddFiles = !isSubmitting && files.length < MAX_ATTACHMENTS;

  return (
    <AppDialog
      open={isOpen}
      onOpenChange={(next) => {
        if (!next) handleClose();
      }}
      title={t('feedback.title')}
      description={t('feedback.subtitle')}
      busy={isSubmitting}
      footer={
        emailApp ? (
          emailApp.footer
        ) : (
          <>
            <Flex justify="center" width={{ initial: '100%', xs: 'auto' }} mr={{ initial: '0', xs: 'auto' }}>
              <Button
                intent="link"
                icon="support_agent"
                disabled={isSubmitting}
                onClick={() => {
                  handleClose();
                  openSupport();
                }}
              >
                {t('feedback.needReply')}
              </Button>
            </Flex>
            <Button intent="secondary" disabled={isSubmitting} onClick={handleClose}>
              {t('feedback.cancel')}
            </Button>
            <Button onClick={handleSubmit} disabled={!canSubmit} loading={isSubmitting}>
              {context && !context.smtpConfigured ? t('support.continue') : t('feedback.submit')}
            </Button>
          </>
        )
      }
    >
      {emailApp ? (
        emailApp.body
      ) : (
        <Flex direction="column" gap="3">
          {context && !context.smtpConfigured && (
            <SmtpNotice supportEmail={context.supportEmail} isAdmin={isAdmin} />
          )}

          <Flex gap="2" wrap="wrap">
            {KINDS.map(({ value, icon, label }) => (
              <Button
                key={value}
                type="button"
                intent="secondary"
                active={kind === value}
                icon={icon}
                disabled={isSubmitting}
                onClick={() => setKind(value)}
                style={{ flex: '1 1 auto' }}
              >
                {t(label)}
              </Button>
            ))}
          </Flex>

          <Box style={{ position: 'relative' }}>
            <TextArea
              value={description}
              onChange={(event) => {
                setDescription(event.target.value.slice(0, MAX_DESCRIPTION));
                if (error) setError(undefined);
              }}
              placeholder={t('feedback.descriptionPlaceholder')}
              aria-label={t('feedback.descriptionPlaceholder')}
              disabled={isSubmitting}
              rows={7}
              style={{ paddingBottom: 28 }}
            />
            <Text
              size="1"
              style={{
                position: 'absolute',
                right: 10,
                bottom: 8,
                pointerEvents: 'none',
                color: 'var(--text-secondary)',
                fontVariantNumeric: 'tabular-nums',
              }}
            >
              {description.length}/{MAX_DESCRIPTION}
            </Text>
          </Box>

          <input
            ref={inputRef}
            type="file"
            accept={ATTACHMENT_ACCEPT}
            multiple
            hidden
            onChange={(event) => addFiles(event.target.files)}
          />

          <button
            type="button"
            className="eased"
            disabled={!canAddFiles}
            aria-label={t('feedback.addFiles')}
            onDragOver={(event) => {
              event.preventDefault();
              if (canAddFiles) setIsDragging(true);
            }}
            onDragLeave={() => setIsDragging(false)}
            onDrop={(event) => {
              event.preventDefault();
              setIsDragging(false);
              if (!isSubmitting) {
                addFiles(event.dataTransfer.files);
              }
            }}
            onClick={() => {
              if (canAddFiles) inputRef.current?.click();
            }}
            style={{
              appearance: 'none',
              font: 'inherit',
              color: 'inherit',
              width: '100%',
              padding: 'var(--space-3)',
              borderRadius: 'var(--radius-3)',
              border: `1px dashed ${isDragging ? 'var(--accent-7)' : 'var(--gray-a6)'}`,
              backgroundColor: isDragging ? 'var(--accent-a2)' : 'var(--surface-subtle)',
              cursor: canAddFiles ? 'pointer' : 'default',
            }}
          >
            <Flex direction="column" align="center" gap="1">
              <MaterialIcon
                name="attach_file"
                size={18}
                color={isDragging ? 'var(--accent-11)' : 'var(--text-secondary)'}
              />
              <Text size="2" weight="medium">
                {t('feedback.addFiles')}
              </Text>
              <Text size="1" align="center" style={{ color: 'var(--text-secondary)' }}>
                {t('feedback.fileHint')}
              </Text>
            </Flex>
          </button>

          {files.length > 0 && (
            <Flex direction="column" gap="2">
              {files.map((file, index) => (
                <Flex
                  key={`${file.name}-${index}`}
                  align="center"
                  gap="2"
                  px="3"
                  py="2"
                  style={{ borderRadius: 'var(--radius-3)', backgroundColor: 'var(--fill-muted)' }}
                >
                  <MaterialIcon name={fileIcon(file.name)} size={18} color="var(--text-secondary)" />
                  <Box minWidth="0" style={{ flex: 1 }}>
                    <Text as="div" size="2" truncate>
                      {file.name}
                    </Text>
                    <Text as="div" size="1" style={{ color: 'var(--text-secondary)' }}>
                      {formatBytes(file.size)}
                    </Text>
                  </Box>
                  <IconButton
                    icon="close"
                    type="button"
                    disabled={isSubmitting}
                    aria-label={t('feedback.removeFile')}
                    onClick={() => setFiles((current) => current.filter((_, i) => i !== index))}
                  />
                </Flex>
              ))}
            </Flex>
          )}

          {error && (
            <Notice tone="danger" role="alert">
              {error}
            </Notice>
          )}
        </Flex>
      )}
    </AppDialog>
  );
}
