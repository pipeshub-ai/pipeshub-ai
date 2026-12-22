import fs from 'fs';
import path from 'path';

import { ApiDocsService } from '../../../modules/api-docs/docs.service';

const OVERLAY = 'openapi-overlay.yaml';

/** The overlay registered for the Data Collection routes, and whether another plug-in replaced this one's. */
let registered: string | undefined;
let replaced = false;

/**
 * Adds the Data Collection routes to the API reference. Next to this file
 * under ts-node; in an image tsc does not emit YAML, so the build copies it to
 * the same path under src. Nothing is added when another plug-in already put
 * its own reference of these routes in place.
 */
export function registerDataCollectionApiDocs(): string | undefined {
  if (replaced) return registered;
  const appRoot = path.resolve(__dirname, '..', '..', '..', '..');
  const overlay = [
    path.join(__dirname, OVERLAY),
    path.join(appRoot, 'src', 'plugins', 'telemetry', 'settings', OVERLAY),
  ].find((candidate) => fs.existsSync(candidate));
  if (overlay !== undefined) ApiDocsService.registerSpecOverlay(overlay);
  registered = overlay;
  return overlay;
}

/**
 * Puts `overlay` in place of this plug-in's reference of the Data Collection
 * routes, for a plug-in that serves them its own way. Whichever of the two
 * registers first, only `overlay` is merged.
 */
export function replaceDataCollectionApiDocs(overlay: string): void {
  if (registered !== undefined)
    ApiDocsService.unregisterSpecOverlay(registered);
  replaced = true;
  registered = overlay;
  ApiDocsService.registerSpecOverlay(overlay);
}

/** Forgets both. For tests. */
export function resetDataCollectionApiDocs(): void {
  if (registered !== undefined)
    ApiDocsService.unregisterSpecOverlay(registered);
  registered = undefined;
  replaced = false;
}
