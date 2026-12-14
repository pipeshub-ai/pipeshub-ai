import express, { RequestHandler } from 'express';
import { existsSync } from 'fs';
import path from 'path';

// The repo's frontend/public/fonts, resolved from src/modules/api-docs (npm run dev) or dist/modules/api-docs.
export const SOURCE_FONTS_DIR = path.resolve(
  __dirname,
  '../../../../../../frontend/public/fonts',
);

/**
 * Serves the dashboard's font files at /fonts from the source tree, for pages this
 * process renders itself (the API docs). The built image copies them into the
 * static directory, which is mounted first and still wins; from a source checkout
 * that directory is empty, and without this the fonts 404. Returns null when the
 * source tree is not present, as in the image.
 */
export function sourceFontsFallback(
  fontsDir: string = SOURCE_FONTS_DIR,
): RequestHandler | null {
  if (!existsSync(fontsDir)) return null;
  return express.static(fontsDir, {
    fallthrough: true,
    index: false,
    setHeaders: (res) => res.setHeader('Cache-Control', 'no-cache'),
  });
}
