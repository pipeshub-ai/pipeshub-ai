import type { TFunction } from 'i18next';

/**
 * Which source workspace to create the token in, for the places that ask someone to connect. Null for a source
 * without workspaces (`workspaceName` absent).
 */
export function workspaceHint(
  t: TFunction,
  {
    workspaceName,
    source,
    name,
  }: { workspaceName: string | null | undefined; source: string; name: string }
): string | null {
  if (workspaceName === undefined) return null;
  const values = { workspace: workspaceName, source, name };
  // A name that already says "workspace" or "connector" takes the wording without the noun.
  const says = (value: string, english: string, noun: string) => {
    const lower = value.toLowerCase();
    return lower.includes(english) || lower.includes(noun.toLowerCase());
  };
  if (workspaceName) {
    const named = says(workspaceName, 'workspace', t('workspace.connectors.userAccess.workspace.noun'));
    return named
      ? t('workspace.connectors.userAccess.workspace.tokenChooseNamed', values)
      : t('workspace.connectors.userAccess.workspace.tokenChoose', values);
  }
  const named = says(name, 'connector', t('workspace.connectors.userAccess.workspace.connectorNoun'));
  return named
    ? t('workspace.connectors.userAccess.workspace.tokenAskNamed', values)
    : t('workspace.connectors.userAccess.workspace.tokenAsk', values);
}
