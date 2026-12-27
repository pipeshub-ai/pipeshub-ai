/**
 * Half an emoji, left by a program that cut the text at a fixed length, becomes the replacement character: UTF-8 cannot
 * hold it, so the search and the model call failed on it.
 */
export const wellFormed = (text: string): string =>
  Buffer.from(text, 'utf8').toString('utf8');
