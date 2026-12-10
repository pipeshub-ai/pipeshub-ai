/**
 * ADR-RUN-01 D1: what a run owes the person, resolved once from its request at admission and pinned as
 * `x.pipeshub.deliverable`: a file the request names or asks for, or an answer in chat. The worker reads the pin and
 * never parses the request again. Python resolves a run admitted before the pin with the same expressions
 * (`harness_core/engines/outcome/deliverable.py`); `contracts/harness/vectors/deliverable.json` pins both.
 */

export type PinnedDeliverable =
  { kind: 'file'; name?: string } | { kind: 'answer' };

/** What the person pasted is not what they ask for: fenced code, an <issue>-style tagged section, quoted lines, a traceback. */
const PASTED =
  /```[\s\S]*?(?:```|(?![\s\S]))|<([A-Za-z][\w-]*)\b[^>\n]*>[\s\S]*?<\/\1\s*>|^[ \t]*>.*$|^Traceback \(most recent call last\):[\s\S]*?(?:\n[ \t]*\n|(?![\s\S]))/gm;
/** A file name the request asks for: the object of an asking verb ("write plan.md"), not a mention, a path or URL, or a dotted module path (`django.utils.html`). */
const FILE_NAME =
  /\b(?:make|create|write|save|produce|generate|export|draft|put|output|prepare)\b(?:[^.\n]|\.(?=\w)){0,80}?(?<![\w/.-])(?!(?:[a-z_][a-z0-9_]*\.){2,}(?:html|json|csv)\b)([A-Za-z0-9][\w.-]{0,100}\.(?:md|markdown|txt|csv|json|docx|xlsx|pdf|pptx|html))\b(?![/.]\w)/i;
/** "make a file", "save it as a markdown document", "write a report file": the request wants a file, as the verb's object. */
const ASKS_FOR_FILE =
  /\b(?:make|create|write|save|produce|generate|give|prepare|build|export|draft|put|output)\b[^.\n]{0,80}?(?:\b(?:a|an|one|as|into|to)\s+(?:[\w-]+\s+){0,3}?(?:\.md\b|(?:file|document|doc|markdown|spreadsheet|csv)\b)|\bdownload(?:able)?\b)/i;

/** Resolved from the person's own words: what they pasted is set aside first. */
export function resolveDeliverable(query: string): PinnedDeliverable {
  const request = query.replace(PASTED, ' ');
  const named = FILE_NAME.exec(request);
  if (named !== null) return { kind: 'file', name: named[1] };
  return ASKS_FOR_FILE.test(request) ? { kind: 'file' } : { kind: 'answer' };
}
