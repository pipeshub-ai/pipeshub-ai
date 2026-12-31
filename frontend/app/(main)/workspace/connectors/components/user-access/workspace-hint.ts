import type { TFunction } from 'i18next';

/**
 * Which source workspace to pick, for the places that ask someone to connect. Null for a source
 * without workspaces (`workspaceName` absent). With `pasteToken` the person makes a token instead
 * of signing in.
 */
export function workspaceHint(
  t: TFunction,
  {
    workspaceName,
    source,
    name,
    pasteToken,
  }: { workspaceName: string | null | undefined; source: string; name: string; pasteToken: boolean }
): string | null {
  if (workspaceName === undefined) return null;
  const values = { workspace: workspaceName, source, name };
  if (workspaceName) {
    return pasteToken
      ? t('workspace.connectors.userAccess.workspace.tokenChoose', values)
      : t('workspace.connectors.userAccess.workspace.choose', values);
  }
  return pasteToken
    ? t('workspace.connectors.userAccess.workspace.tokenAsk', values)
    : t('workspace.connectors.userAccess.workspace.ask', values);
}
