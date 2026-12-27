import { describeFailure } from '@/lib/api/error-description';

const SENTENCE_END = /[.!?…。！？।)"'”’»]$/;
const HAN_OR_KANA = /[぀-ヿ㐀-鿿]$/;
const DEVANAGARI = /[ऀ-ॿ]$/;

// Some of these sentences carry no full stop in any locale ("Could not load
// your agent sign-ins"), and the reason run on after one reads as a single
// broken sentence. Ended in the script's own full stop.
function endSentence(text: string): string {
  const trimmed = text.trimEnd();
  if (SENTENCE_END.test(trimmed)) return trimmed;
  if (HAN_OR_KANA.test(trimmed)) return `${trimmed}。`;
  if (DEVANAGARI.test(trimmed)) return `${trimmed}।`;
  return `${trimmed}.`;
}

/**
 * The inline text for something that failed to load: our sentence saying what
 * failed, then the server's reason when it was written for a reader, and the
 * reference an admin can find it by. Technical text never shows; then only
 * `generic` does.
 */
export function loadFailureText(generic: string, error: unknown): string {
  const detail = describeFailure(error);
  return detail ? `${endSentence(generic)} ${detail}` : generic;
}
