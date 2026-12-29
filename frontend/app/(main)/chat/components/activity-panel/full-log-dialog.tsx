'use client';

import React, { useEffect, useMemo, useState } from 'react';
import { Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { useTranslation } from 'react-i18next';
import { ChatApi } from '../../api';
import { redactText } from '../../approval-preview';
import { plainTerminalText } from '../../code-tasks';
import type { ActivityCommand, DurableAgentRunHandle } from '../../types';
import { TerminalOutput } from './terminal-output';

type LogState = { status: 'loading' } | { status: 'ready'; text: string } | { status: 'failed' };

function download(text: string, commandId: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = `command-${commandId}.log`;
  link.click();
  URL.revokeObjectURL(url);
}

/** A command's full redacted log, read on demand (it can be up to 1 MiB), windowed like the live output. */
export function FullLogDialog({
  run,
  command,
  onClose,
}: {
  run: DurableAgentRunHandle;
  command: ActivityCommand;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<LogState>({ status: 'loading' });
  const { commandId } = command;

  useEffect(() => {
    let alive = true;
    ChatApi.getCommandLog(run, commandId)
      .then((text) => alive && setState({ status: 'ready', text: redactText(text).text }))
      .catch(() => alive && setState({ status: 'failed' }));
    return () => {
      alive = false;
    };
  }, [run, commandId]);

  const lines = useMemo(() => {
    if (state.status !== 'ready') return [];
    const text = plainTerminalText(state.text);
    const all = text.endsWith('\n') ? text.slice(0, -1).split('\n') : text.split('\n');
    return all.map((line) => ({ text: line, stream: 'stdout' as const }));
  }, [state]);

  return (
    <AppDialog
      open
      onOpenChange={(open) => !open && onClose()}
      width="xl"
      title={t('activityPanel.log.title')}
      footer={
        <>
          <Button intent="secondary" onClick={onClose}>
            {t('common.close')}
          </Button>
          {state.status === 'ready' ? (
            <Button icon="download" onClick={() => download(state.text, commandId)}>
              {t('activityPanel.log.download')}
            </Button>
          ) : null}
        </>
      }
    >
      <Text as="p" size="1" style={{ color: 'var(--text-secondary)', fontFamily: 'monospace', marginBottom: 'var(--space-3)', wordBreak: 'break-all' }}>
        $ {command.command}
      </Text>
      {state.status === 'loading' ? (
        <ListSkeleton variant="text" count={8} statusLabel={t('activityPanel.log.loading')} />
      ) : null}
      {state.status === 'failed' ? (
        <Notice tone="danger" role="alert">
          {t('activityPanel.log.failed')}
        </Notice>
      ) : null}
      {state.status === 'ready' ? (
        <div className="enter-fade">
          <TerminalOutput lines={lines} label={t('activityPanel.log.label', { command: command.command })} maxHeight={480} />
        </div>
      ) : null}
    </AppDialog>
  );
}
