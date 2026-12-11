/**
 * Mongoose 9 prints a deprecation warning on every `findOneAndUpdate`, `findByIdAndUpdate` or
 * `findOneAndReplace` call that passes `new` (or `returnOriginal`); a call on a timer filled the
 * log with one warning every few seconds. `returnDocument: 'after'` asks for the same document.
 */
import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import ts from 'typescript';

const SRC = path.resolve(__dirname, '../../../src');
const CALLS = new Set([
  'findOneAndUpdate',
  'findByIdAndUpdate',
  'findOneAndReplace',
]);
const DEPRECATED = new Set(['new', 'returnOriginal']);
const MAY_MATCH = [
  /\b(?:findOneAndUpdate|findByIdAndUpdate|findOneAndReplace)\b/,
  /\b(?:new|returnOriginal)\s*:/,
];

function sourceFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(full);
    return entry.name.endsWith('.ts') && !entry.name.endsWith('.d.ts')
      ? [full]
      : [];
  });
}

/** `file:line` of each such call whose options object names a deprecated option. */
export function deprecatedReturnOptions(file: string, text: string): string[] {
  const source = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true);
  const found: string[] = [];
  const visit = (node: ts.Node): void => {
    if (
      ts.isCallExpression(node) &&
      ts.isPropertyAccessExpression(node.expression) &&
      CALLS.has(node.expression.name.text)
    ) {
      for (const arg of node.arguments) {
        if (!ts.isObjectLiteralExpression(arg)) continue;
        for (const prop of arg.properties) {
          if (
            prop.name &&
            ts.isIdentifier(prop.name) &&
            DEPRECATED.has(prop.name.text)
          ) {
            const { line } = source.getLineAndCharacterOfPosition(
              prop.getStart(),
            );
            found.push(`${path.relative(SRC, file)}:${String(line + 1)}`);
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(source);
  return found;
}

describe('Mongoose return-document option', () => {
  it('finds the deprecated option in a call', () => {
    const text =
      "M.findOneAndUpdate({}, {}, { sort: { a: 1 }, new: true });\nM.findOneAndUpdate({}, {}, { returnDocument: 'after' });";
    expect(deprecatedReturnOptions(path.join(SRC, 'x.ts'), text)).to.deep.equal(
      ['x.ts:1'],
    );
  });

  it('no call in src passes `new` or `returnOriginal`', () => {
    // Only files that name such a call and such an option are parsed: parsing all of src is slow.
    const found = sourceFiles(SRC).flatMap((file) => {
      const text = fs.readFileSync(file, 'utf8');
      return MAY_MATCH.every((pattern) => pattern.test(text))
        ? deprecatedReturnOptions(file, text)
        : [];
    });
    expect(found).to.deep.equal([]);
  });
});
