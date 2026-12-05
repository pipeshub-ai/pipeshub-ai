import { z } from 'zod';

/**
 * Which of a code file's points a vector search may match: `units` (or leaving
 * it out) searches every point it has, `summary` only its record summary (other
 * records are searched as usual). An experiment for measuring retrieval on code.
 * One schema for the chat, search and retrieve routes.
 */
export const codeVectorScopeSchema = z.enum(['units', 'summary']);

export type CodeVectorScope = z.infer<typeof codeVectorScopeSchema>;
