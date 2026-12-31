import type { TFunction } from 'i18next';
import type { Connector } from '../../types';
import { CUSTOM_SOURCE_TYPE } from './api';

/**
 * The catalogue's view of custom sources, named as a type: the registry does not list it, so a card would be named
 * after one source. With the Labs switch off only the sources that exist stay, so an admin can still remove them.
 */
export function showCustomSources(connectors: Connector[], t: TFunction): Connector[] {
  return connectors.map((c) =>
    c.type === CUSTOM_SOURCE_TYPE
      ? { ...c, name: t('workspace.customSources.title'), appDescription: t('workspace.customSources.subtitle') }
      : c,
  );
}
