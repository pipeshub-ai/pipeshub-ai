/**
 * Whether every write of conversations is followed by its change row: each function of the seam that writes is listed
 * in `SEAM_WRITE_DUTIES`, a function said to write change rows still calls one, and no module outside the seam writes
 * message rows unless it is listed as doing so, with why.
 */
import * as ts from 'typescript';
import type { FileFindings } from './conversation-write-analysis';
import {
  CHANGE_CALL,
  MESSAGE_ROWS,
  SEAM,
  type SeamWriteDuty,
  type Writer,
} from './conversation-stores';

export interface FunctionSpan {
  name: string;
  startLine: number;
  endLine: number;
  text: string;
  /** The calls it makes, as their callee is written (`this.changed`, `appendChanges`): code, never a comment or a string. */
  calls: string[];
}

const nameOf = (node: ts.Node): string | undefined => {
  if ((ts.isMethodDeclaration(node) || ts.isFunctionDeclaration(node)) && node.name) return node.name.getText();
  if ((ts.isArrowFunction(node) || ts.isFunctionExpression(node)) && ts.isVariableDeclaration(node.parent)) {
    return node.parent.name.getText();
  }
  return undefined;
};

/** The named functions of a module (methods, function declarations, functions bound to a `const`), outermost first. */
export function functionsOf(fileName: string, text: string): FunctionSpan[] {
  const file = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true);
  const spans: FunctionSpan[] = [];
  const visit = (node: ts.Node): void => {
    const name = nameOf(node);
    if (name !== undefined) {
      const calls: string[] = [];
      const call = (inner: ts.Node): void => {
        if (ts.isCallExpression(inner)) calls.push(inner.expression.getText());
        ts.forEachChild(inner, call);
      };
      ts.forEachChild(node, call);
      spans.push({
        name,
        startLine: file.getLineAndCharacterOfPosition(node.getStart()).line + 1,
        endLine: file.getLineAndCharacterOfPosition(node.getEnd()).line + 1,
        text: node.getText(),
        calls,
      });
    }
    ts.forEachChild(node, visit);
  };
  visit(file);
  return spans;
}

/** The innermost named function around `line`, or `<module>`. */
export const enclosing = (spans: readonly FunctionSpan[], line: number): string =>
  spans.filter((s) => s.startLine <= line && line <= s.endLine).at(-1)?.name ?? '<module>';

export interface DutyProblems {
  /** A function of the seam that writes and is not listed. */
  unlisted: string[];
  /** A listed function that no longer writes, or is gone. */
  stale: string[];
  /** A function said to write its change rows (or to have them written by another) that does not. */
  silent: string[];
}

export function dutyProblems(
  found: ReadonlyMap<string, FileFindings>,
  duties: Readonly<Record<string, SeamWriteDuty>>,
  sourceOf: (path: string) => string | undefined,
): DutyProblems {
  const spansOf = new Map<string, FunctionSpan[]>();
  const spans = (path: string): FunctionSpan[] => {
    let known = spansOf.get(path);
    if (known === undefined) {
      const text = sourceOf(path);
      known = text === undefined ? [] : functionsOf(path, text);
      spansOf.set(path, known);
    }
    return known;
  };
  const writing = new Set<string>();
  for (const [path, findings] of found) {
    if (!path.startsWith(SEAM)) continue;
    for (const write of findings.writes) writing.add(`${path}::${enclosing(spans(path), write.line)}`);
  }
  const callsOf = (key: string): string[] | undefined => {
    const [path, name] = key.split('::') as [string, string];
    return spans(path).find((s) => s.name === name)?.calls;
  };
  const unlisted = [...writing].filter((key) => duties[key] === undefined).sort();
  const stale = Object.keys(duties).filter((key) => !writing.has(key)).sort();
  const silent: string[] = [];
  for (const [key, duty] of Object.entries(duties)) {
    if (!writing.has(key)) continue;
    const emitters = 'emits' in duty ? [key] : 'emittedBy' in duty ? duty.emittedBy : [];
    for (const emitter of emitters) {
      const calls = callsOf(emitter);
      if (calls === undefined || !calls.some((callee) => CHANGE_CALL.test(`${callee}(`)))
        silent.push(`${key} (by ${emitter})`);
    }
    if ('none' in duty && duty.none.trim().split(/\s+/).length < 4) silent.push(`${key} (no reason)`);
  }
  return { unlisted, stale, silent };
}

/** Writers outside the seam that write message rows without saying so, or say nothing about change rows. */
export function outsideRowProblems(
  found: ReadonlyMap<string, FileFindings>,
  writers: Readonly<Record<string, Writer>>,
): string[] {
  const problems: string[] = [];
  for (const [path, writer] of Object.entries(writers)) {
    if (writer.changeRows.trim().split(/\s+/).length < 4) problems.push(`${path}: no reason for its change rows`);
    const rows = (found.get(path)?.writes ?? []).filter((w) => MESSAGE_ROWS.test(w.what));
    if (rows.length > 0 && writer.writesMessageRows !== true) {
      problems.push(`${path} writes message rows: ${rows.map((w) => `${String(w.line)} ${w.what}`).join('; ')}`);
    }
  }
  return problems;
}
