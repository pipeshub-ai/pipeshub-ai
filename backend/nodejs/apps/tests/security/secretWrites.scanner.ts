import ts from 'typescript';

/**
 * Finds writes of secret-bearing keys outside the key-value layer and the updateConfig primitive, and direct access to
 * the key-value store. Every key the encrypted stores encrypt is secret-bearing, so the rule is about the write, not about
 * how the read before it was written:
 *
 *   W1  `<x>.set(...)`, `.compareAndSet(...)`, `.createKey(...)`, `.updateValue(...)` where the receiver is a
 *       key-value store (a name containing kv, keyValue or store, or `this.kv...`) or the first argument is a
 *       '/services/...' literal or a configPaths expression;
 *   W2  a direct store: an import of a store provider or KeyValueStoreFactory (getRawStore() returns the guarded
 *       KeyValueStoreService, whose set() refuses an existing secret at runtime, so its writes are W1 findings).
 *
 * Sites not yet moved onto updateConfig are listed in secret-write-baseline.txt as `path::function`; the list can only
 * shrink (a listed site that no longer exists fails too).
 */

const WRITE_NAMES = new Set(['set', 'compareAndSet', 'createKey', 'updateValue']);
const KV_RECEIVER = /kv|keyvalue|store/i;
// The store layer itself: the stores, the guarded service and its wrappers, the primitive, and decorators of the
// key-value interface (`*WriteHooks.ts`, `config-audit.ts`: they forward to the guarded service, adding the mirror writes
// or the audit line).
const EXEMPT = [
  /(^|\/)libs\/keyValueStore\//,
  /(^|\/)libs\/services\/keyValueStore\w*\.service\.ts$/,
  /(^|\/)libs\/secrets\//,
  /(^|\/)configuration_manager\/utils\/(\w+WriteHooks|config-audit)\.ts$/,
];
const PROVIDER_IMPORT = /keyValueStore\/(providers|keyValueStoreFactory)/;
// A write to a store that holds no configuration key, named like one, carries this marker in a comment on the line
// before it, with the reason; every other `*store` write stays a finding.
const NOT_CONFIG_MARKER = 'secret-writes: not a configuration key';

export interface Finding {
  line: number;
  functionName: string;
  rule: 'W1' | 'W2';
}

const isFunctionLike = (node: ts.Node): node is ts.FunctionLikeDeclaration =>
  ts.isFunctionDeclaration(node) ||
  ts.isMethodDeclaration(node) ||
  ts.isArrowFunction(node) ||
  ts.isFunctionExpression(node) ||
  ts.isConstructorDeclaration(node);

const nameOf = (fn: ts.Node | undefined): string => {
  let node: ts.Node | undefined = fn;
  while (node) {
    if (isFunctionLike(node)) {
      if (node.name && ts.isIdentifier(node.name)) return node.name.text;
      const parent = node.parent;
      if (ts.isVariableDeclaration(parent) && ts.isIdentifier(parent.name)) return parent.name.text;
      if (ts.isPropertyAssignment(parent) && ts.isIdentifier(parent.name)) return parent.name.text;
    }
    node = node.parent;
  }
  return '<module>';
};

const firstArgLooksLikeAKey = (call: ts.CallExpression): boolean => {
  const arg = call.arguments[0];
  if (!arg) return false;
  if (ts.isStringLiteralLike(arg)) return arg.text.startsWith('/services/') || arg.text.includes('/services/');
  if (ts.isTemplateExpression(arg)) return arg.head.text.includes('/services/');
  return /configPaths/.test(arg.getText());
};

export const scanSource = (source: string, fileName: string): Finding[] => {
  const normalised = fileName.replace(/\\/g, '/');
  if (EXEMPT.some((e) => e.test(normalised))) return [];
  const sf = ts.createSourceFile(fileName, source, ts.ScriptTarget.Latest, true);
  const findings: Finding[] = [];
  const line = (n: ts.Node) => sf.getLineAndCharacterOfPosition(n.getStart(sf)).line + 1;

  const markedNotConfig = (node: ts.Node): boolean => {
    const row = sf.getLineAndCharacterOfPosition(node.getStart(sf)).line;
    const before = row > 0 ? sf.text.split('\n')[row - 1] ?? '' : '';
    return before.trim().startsWith('//') && before.includes(NOT_CONFIG_MARKER);
  };

  const visit = (node: ts.Node): void => {
    if (ts.isImportDeclaration(node) && !node.importClause?.isTypeOnly && ts.isStringLiteral(node.moduleSpecifier) && PROVIDER_IMPORT.test(node.moduleSpecifier.text)) {
      findings.push({ line: line(node), functionName: '<module>', rule: 'W2' });
    }
    if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)) {
      const name = node.expression.name.text;
      const receiver = node.expression.expression.getText(sf);
      if (
        WRITE_NAMES.has(name) &&
        ((KV_RECEIVER.test(receiver) && !markedNotConfig(node)) || firstArgLooksLikeAKey(node)) &&
        !/^(this\.)?(cache|map|headers|res|response|set|params)\b/i.test(receiver)
      ) {
        // `new Set().set` style collections have no '/services/' key and no kv-like receiver; the guard above is the rest.
        findings.push({ line: line(node), functionName: nameOf(node), rule: 'W1' });
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return findings;
};
