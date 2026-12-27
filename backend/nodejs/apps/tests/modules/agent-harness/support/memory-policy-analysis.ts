/**
 * Finds every use of a memory policy function in the stores, with the TypeScript compiler and its type checker: a
 * named or aliased import, a namespace import, a re-export through another module and `import x = require` all
 * resolve to the function's own declaration, so each is seen as the use it is. A plain `require()` or `import()` is
 * untyped, so any of the memory domain counts as a use.
 */
import { relative, resolve, sep } from 'path';
import * as ts from 'typescript';

export interface PolicyUse {
  /** Relative to `src`, forward slashes. */
  file: string;
  line: number;
  what: string;
}

export interface PolicyAnalysisInput {
  src: string;
  tsconfig: string;
  /** Folders under `src` whose files may not use memory policy. */
  scopes: string[];
  /** The memory domain module, under `src`, without extension. */
  policyModule: string;
  policy: string[];
  /** In-memory files (absolute path → text) added to the program, for fixtures; they are checked too. */
  extra: Record<string, string>;
}

export function memoryPolicyUses(input: PolicyAnalysisInput): PolicyUse[] {
  const parsed = ts.getParsedCommandLineOfConfigFile(input.tsconfig, { noEmit: true }, {
    ...ts.sys,
    onUnRecoverableConfigFileDiagnostic: (d) => {
      throw new Error(ts.flattenDiagnosticMessageText(d.messageText, '\n'));
    },
  });
  if (parsed === undefined) throw new Error(`cannot read ${input.tsconfig}`);
  const options = { ...parsed.options, noEmit: true, skipLibCheck: true, incremental: false, composite: false };
  const host = ts.createCompilerHost(options, true);
  const virtual = new Map(Object.entries(input.extra));
  const getSourceFile = host.getSourceFile.bind(host);
  host.getSourceFile = (fileName, languageVersion, onError, shouldCreate) => {
    const text = virtual.get(fileName);
    return text !== undefined
      ? ts.createSourceFile(fileName, text, languageVersion, true)
      : getSourceFile(fileName, languageVersion, onError, shouldCreate);
  };
  const fileExists = host.fileExists.bind(host);
  host.fileExists = (fileName) => virtual.has(fileName) || fileExists(fileName);
  const directoryExists = host.directoryExists?.bind(host);
  host.directoryExists = (dir) =>
    [...virtual.keys()].some((f) => f.startsWith(`${dir}/`)) || (directoryExists?.(dir) ?? ts.sys.directoryExists(dir));
  const readFile = host.readFile.bind(host);
  host.readFile = (fileName) => virtual.get(fileName) ?? readFile(fileName);

  const scopes = input.scopes.map((scope) => resolve(input.src, scope) + sep);
  const inScope = (fileName: string): boolean => virtual.has(fileName) || scopes.some((s) => fileName.startsWith(s));
  const policyFile = resolve(input.src, `${input.policyModule}.ts`);
  const roots = parsed.fileNames.filter(inScope).concat([...virtual.keys(), policyFile]);
  const program = ts.createProgram({ rootNames: roots, options, host });
  const checker = program.getTypeChecker();

  const domain = program.getSourceFile(policyFile);
  const moduleSymbol = domain === undefined ? undefined : checker.getSymbolAtLocation(domain);
  if (moduleSymbol === undefined) throw new Error(`${input.policyModule} is not a module of the program`);
  const policy = new Set(
    checker
      .getExportsOfModule(moduleSymbol)
      .filter((symbol) => input.policy.includes(symbol.name))
      .map((symbol) => (symbol.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(symbol) : symbol)),
  );
  if (policy.size !== input.policy.length) {
    throw new Error(`the memory domain no longer exports every policy function: ${input.policy.join(', ')}`);
  }

  const uses: PolicyUse[] = [];
  for (const file of program.getSourceFiles()) {
    if (file.isDeclarationFile || !inScope(file.fileName)) continue;
    const path = relative(input.src, file.fileName).split(sep).join('/');
    const at = (node: ts.Node, what: string): void => {
      uses.push({ file: path, line: file.getLineAndCharacterOfPosition(node.getStart()).line + 1, what });
    };
    const record = (node: ts.Node, found: ts.Symbol | undefined): void => {
      const symbol = found !== undefined && found.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(found) : found;
      if (symbol !== undefined && policy.has(symbol)) at(node, symbol.name);
    };
    /** Whether a module (`specifier` of an `export *`) exports a policy function, under any name. */
    const exportsPolicy = (specifier: ts.Expression): boolean => {
      const target = checker.getSymbolAtLocation(specifier);
      return (
        target !== undefined &&
        checker
          .getExportsOfModule(target)
          .some((symbol) => policy.has(symbol.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(symbol) : symbol))
      );
    };
    const visit = (node: ts.Node): void => {
      if (ts.isIdentifier(node)) {
        record(node, checker.getSymbolAtLocation(node));
      } else if (ts.isElementAccessExpression(node) && ts.isStringLiteralLike(node.argumentExpression)) {
        // `m['memoryPin']` on a namespace: the literal names the module's export.
        record(node, checker.getTypeAtLocation(node.expression).getProperty(node.argumentExpression.text));
      } else if (
        ts.isExportDeclaration(node) &&
        !node.isTypeOnly &&
        (node.exportClause === undefined || ts.isNamespaceExport(node.exportClause)) &&
        node.moduleSpecifier !== undefined &&
        exportsPolicy(node.moduleSpecifier)
      ) {
        at(node, 'wildcard re-export of memory policy');
      } else if (
        ts.isCallExpression(node) &&
        (node.expression.kind === ts.SyntaxKind.ImportKeyword ||
          (ts.isIdentifier(node.expression) && node.expression.text === 'require')) &&
        node.arguments.length > 0 &&
        ts.isStringLiteralLike(node.arguments[0]!)
      ) {
        const target = ts.resolveModuleName(node.arguments[0].text, file.fileName, options, host).resolvedModule;
        if (target?.resolvedFileName === policyFile) at(node, 'untyped load of the memory domain');
      }
      ts.forEachChild(node, visit);
    };
    visit(file);
  }
  return uses;
}
