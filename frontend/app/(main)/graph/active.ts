/** The code graph explorer is on unless a build turns it off with NEXT_PUBLIC_GRAPH_EXPLORER_ACTIVE=false. */
export const GRAPH_EXPLORER_ACTIVE = process.env.NEXT_PUBLIC_GRAPH_EXPLORER_ACTIVE !== 'false';
