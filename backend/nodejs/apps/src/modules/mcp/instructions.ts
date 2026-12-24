/**
 * Claude Code keeps only the first 4,096 characters of a server's instructions
 * and drops the rest without a word, often mid-sentence.
 */
export const INSTRUCTIONS_MAX = 4096;

/**
 * `instructions` with `section` appended, or `instructions` alone when the two
 * together would pass `INSTRUCTIONS_MAX`. The section is left out whole rather
 * than cut by the client: the text ahead of it (the package's search-and-read
 * rules, then the sections appended before it) matters more, and each section's
 * tools carry their own descriptions. A section left out comes back by itself
 * once the text ahead of it is short enough.
 */
export function withSection(instructions: string, section: string): string {
  if (section === '') return instructions;
  const served = instructions + section;
  return served.length <= INSTRUCTIONS_MAX ? served : instructions;
}
