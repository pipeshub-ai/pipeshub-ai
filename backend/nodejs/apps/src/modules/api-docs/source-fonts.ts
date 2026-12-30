import express, { RequestHandler } from 'express';
import { existsSync } from 'fs';
import path from 'path';

/**
 * The nearest `frontend/public/fonts` above `startDir`, or null. The API package
 * sits at different depths: backend/nodejs/apps in a checkout, /app/backend with
 * the frontend at /app/frontend in the hot-reload containers. The runtime image
 * has no frontend tree, so there this is null.
 */
export function findSourceFontsDir(
  startDir: string = __dirname,
): string | null {
  for (let dir = path.resolve(startDir); ; dir = path.dirname(dir)) {
    const fonts = path.join(dir, 'frontend', 'public', 'fonts');
    if (existsSync(fonts)) return fonts;
    if (path.dirname(dir) === dir) return null;
  }
}

/**
 * Serves the dashboard's font files at /fonts from the source tree, for pages this
 * process renders itself (the API docs). The built image copies them into the
 * static directory, which is mounted first and still wins; from a source checkout
 * that directory is empty, and without this the fonts 404. Returns null when the
 * source tree is not present, as in the image.
 */
export function sourceFontsFallback(
  fontsDir: string | null = findSourceFontsDir(),
): RequestHandler | null {
  if (fontsDir === null || !existsSync(fontsDir)) return null;
  return express.static(fontsDir, {
    fallthrough: true,
    index: false,
    setHeaders: (res) => res.setHeader('Cache-Control', 'no-cache'),
  });
}
