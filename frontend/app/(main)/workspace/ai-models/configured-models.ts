import type { ConfiguredModel } from './types';

/**
 * The model lists in the `models` object of `GET /ai-models`. That object is the stored document,
 * not a map of lists: beside one array per model type it carries `modelRoles` (an object, always
 * sent), `aiMode` (an object, once a mode is saved), and older documents may still hold strings.
 * Only array members are model lists, and only object entries in them are models; anything else
 * is left out, so a member this build does not know never breaks a page.
 */
export function readConfiguredModels(raw: unknown): Record<string, ConfiguredModel[]> {
  const lists: Record<string, ConfiguredModel[]> = {};
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return lists;
  for (const [modelType, entries] of Object.entries(raw as Record<string, unknown>)) {
    if (!Array.isArray(entries)) continue;
    lists[modelType] = entries.filter(
      (entry): entry is ConfiguredModel => !!entry && typeof entry === 'object' && !Array.isArray(entry),
    );
  }
  return lists;
}

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

/** modelKey → the name the admin knows the model by. Entries without a key are skipped. */
export function configuredModelNames(raw: unknown): Map<string, string> {
  const names = new Map<string, string>();
  for (const models of Object.values(readConfiguredModels(raw))) {
    for (const model of models) {
      const key = text(model.modelKey);
      if (!key) continue;
      const configuration =
        model.configuration && typeof model.configuration === 'object' ? model.configuration : undefined;
      names.set(
        key,
        text(model.modelFriendlyName) || text(configuration?.modelFriendlyName) || text(configuration?.model) || key,
      );
    }
  }
  return names;
}
