import { RENAMED_SIGN_IN_METHODS } from '../../../edition';
import { configPaths } from '../paths/paths';

/**
 * Which stored settings Microsoft sign-in runs on. An install upgraded from the Azure AD method can still hold them
 * under the old key, where an edition that renamed the method reads them.
 */
export async function readMicrosoftSettings<
  Settings extends Record<string, unknown>,
>(
  read: (path: string) => Promise<Settings | null>,
): Promise<{ path: string; config: Settings | null }> {
  const microsoft = await read(configPaths.auth.microsoft);
  if (!microsoft?.clientId && RENAMED_SIGN_IN_METHODS.azureAd === 'microsoft') {
    const azureAd = await read(configPaths.auth.azureAD);
    if (azureAd?.clientId)
      return { path: configPaths.auth.azureAD, config: azureAd };
  }
  return { path: configPaths.auth.microsoft, config: microsoft };
}
