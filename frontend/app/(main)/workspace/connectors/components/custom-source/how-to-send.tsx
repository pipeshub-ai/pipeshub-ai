'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { pushAddresses } from './api';
import { CopyValue } from './shared';

/** Single quotes for a shell: an address or an id never breaks out of them. */
const quoted = (value: string) => `'${value.replace(/'/g, `'\\''`)}'`;

/** The two requests a program makes. The secret is read from its environment, never written into the example. */
export function sampleRequests(sourceId: string, clientId: string): string {
  const { token, push } = pushAddresses(sourceId);
  return [
    `TOKEN=$(curl -sS -X POST ${quoted(token)} \\`,
    `  -d grant_type=client_credentials -d scope=connector:ingest \\`,
    `  -d client_id=${quoted(clientId)} -d client_secret="$CLIENT_SECRET" |`,
    `  sed -n 's/.*"access_token":"\\([^"]*\\)".*/\\1/p')`,
    '',
    `curl -X POST ${quoted(`${push}/items`)} \\`,
    `  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \\`,
    `  -d '{"items":[{"id":"note-1","version":1,"title":"Hello",`,
    `       "content":{"mimeType":"text/plain","text":"My first note"},`,
    `       "access":{"version":1,"inheritFrom":"none",`,
    `                 "grants":[{"type":"user","email":"person@example.com"}]}}]}'`,
  ].join('\n');
}

export function HowToSend({ sourceId, clientId }: { sourceId: string; clientId: string }) {
  const { t } = useTranslation();
  const { token, push } = pushAddresses(sourceId);
  return (
    <Flex direction="column" gap="3" style={{ minWidth: 0 }}>
      <CopyValue label={t('workspace.customSources.send.tokenAddress')} value={token} />
      <CopyValue label={t('workspace.customSources.send.pushAddress')} value={push} />
      <CopyValue label={t('workspace.customSources.send.example')} value={sampleRequests(sourceId, clientId)} />
    </Flex>
  );
}
