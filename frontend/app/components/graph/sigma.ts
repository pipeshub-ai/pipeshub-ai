/**
 * The shared picture. The data explorer draws with this Sigma renderer.
 * The code and knowledge tabs keep the graph page's own engine so a code
 * link still lays out in caller/callee columns; both pages import the renderer
 * from here.
 */
export { hasWebgl2, LARGE_VIEW, RICH_VIEW, Renderer } from '@/app/(main)/data-explorer/engine/renderer';
export type { Theme } from '@/app/(main)/data-explorer/engine/renderer';
