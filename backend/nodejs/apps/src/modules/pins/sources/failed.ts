import { Logger } from '../../../libs/services/logger.service';
import { classifyError } from '../../../libs/utils/error-class';
import type { PinKind } from '../../../libs/repositories/item-pin';

const logger = Logger.getInstance({ service: 'Pins' });

/** One line for a store that could not be read. The list is answered without it, so nobody else reports it. No id. */
export function sourceFailed(kind: PinKind, error: unknown): void {
  logger.warn('pins.source_failed', {
    kind,
    error_class: classifyError(error),
  });
}
