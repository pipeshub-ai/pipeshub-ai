import { getBrandConfig } from '../../libs/branding';

export interface ServerIcon {
  src: string;
  mimeType: string;
  sizes: string[];
}

/**
 * The icons `initialize` reports. MCP clients must render PNG but only should render SVG, so the PNG comes first;
 * a white-label install supplies an SVG only. Files are on the server's own origin, which clients may require.
 */
export function serverIcons(publicUrl: string): ServerIcon[] {
  const base = publicUrl.replace(/\/+$/, '');
  const svg = {
    src: `${base}/icon.svg`,
    mimeType: 'image/svg+xml',
    sizes: ['any'],
  };
  if (getBrandConfig().hasCustomFavicon) return [svg];
  return [
    { src: `${base}/icon-256.png`, mimeType: 'image/png', sizes: ['256x256'] },
    svg,
  ];
}
