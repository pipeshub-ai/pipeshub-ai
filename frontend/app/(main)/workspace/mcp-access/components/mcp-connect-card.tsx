'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Tabs, Text } from '@radix-ui/themes';
import { CopyButton } from '@/app/components/ui/copy-button';
import { CopyField, useCopyFailedToast } from '@/app/(main)/workspace/components/copy-field';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';

export const MCP_CLIENTS = ['claude', 'chatgpt', 'cursor', 'vscode', 'claudeCode'] as const;
export type McpClient = (typeof MCP_CLIENTS)[number];

/** Single-quotes a value for a POSIX shell, so `?`, `[` or `]` in a URL are not read as a glob (zsh stops on one). */
function shellQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

/** What to paste into each client's own config, for the clients configured by file or command. */
export function clientSnippet(client: McpClient, url: string): string | undefined {
  switch (client) {
    case 'cursor':
      return JSON.stringify({ mcpServers: { pipeshub: { url } } }, null, 2);
    case 'vscode':
      return JSON.stringify({ servers: { pipeshub: { type: 'http', url } } }, null, 2);
    case 'claudeCode':
      return `claude mcp add --transport http pipeshub ${shellQuote(url)}`;
    default:
      return undefined;
  }
}

/** The endpoint and how each client connects to it. Users sign in themselves, so no secret is shown. */
export function McpConnectCard({ url }: { url: string }) {
  const { t } = useTranslation();
  const [client, setClient] = useState<McpClient>('claude');
  const snippet = clientSnippet(client, url);
  const tipKey = `workspace.mcpAccess.connect.clients.${client}.tip`;
  const tip = t(tipKey);
  const onCopied = useCopyFailedToast();

  return (
    <SettingsSection
      title={t('workspace.mcpAccess.connect.title')}
      description={t('workspace.mcpAccess.connect.description')}
    >
      <Flex direction="column" gap="1">
        <Text as="label" htmlFor="mcp-endpoint" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('workspace.mcpAccess.connect.endpointLabel')}
        </Text>
        <CopyField id="mcp-endpoint" value={url} copyLabel={t('workspace.mcpAccess.connect.copyEndpoint')} />
      </Flex>

      <Tabs.Root value={client} onValueChange={(value) => setClient(value as McpClient)}>
        <AnimatedTabsList size="1" aria-label={t('workspace.mcpAccess.connect.clientsLabel')} style={{ flexWrap: 'wrap' }}>
          {MCP_CLIENTS.map((id) => (
            <Tabs.Trigger key={id} value={id}>
              {t(`workspace.mcpAccess.connect.clients.${id}.label`)}
            </Tabs.Trigger>
          ))}
        </AnimatedTabsList>
        <Tabs.Content value={client}>
          <Flex direction="column" gap="2" pt="3">
            <Text size="2" style={{ color: 'var(--text-primary)' }}>
              {t(`workspace.mcpAccess.connect.clients.${client}.steps`)}
            </Text>
            {snippet && (
              <Flex gap="2" align="start">
                <Box
                  asChild
                  style={{
                    flex: 1,
                    minWidth: 0,
                    margin: 0,
                    padding: 'var(--space-3)',
                    borderRadius: 'var(--radius-2)',
                    background: 'var(--fill-ghost-hover)',
                    fontFamily: 'var(--code-font-family)',
                    fontSize: 'var(--font-size-1)',
                    lineHeight: '18px',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-all',
                    color: 'var(--text-primary)',
                  }}
                >
                  <pre>{snippet}</pre>
                </Box>
                {/* Keyed by the snippet, so "Copied" does not carry over to another client's configuration. */}
                <CopyButton
                  key={snippet}
                  intent="secondary"
                  size="md"
                  text={snippet}
                  label={t('workspace.mcpAccess.connect.copySnippet')}
                  onCopied={onCopied}
                />
              </Flex>
            )}
            {tip !== tipKey && (
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {tip}
              </Text>
            )}
          </Flex>
        </Tabs.Content>
      </Tabs.Root>
    </SettingsSection>
  );
}
