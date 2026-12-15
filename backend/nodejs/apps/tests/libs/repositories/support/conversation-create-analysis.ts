/**
 * Where the source creates a conversation through the repository: every use of `ConversationRepository.createSession`
 * or `openSession`, found by symbol with the type checker (an alias, `repo['createSession']`, a bound or passed method
 * included), outside the repository's own package. For a call, whether its fields name the conversation it copies
 * (`copyOf`). Used by `conversation-copy-paths.test.ts`.
 */
import * as ts from 'typescript';
import { relative, sep } from 'path';

export type CopyOf =
  /** `copyOf` names a source: an expression whose type cannot be undefined. */
  | 'named'
  /** `copyOf` is present but may be undefined (`copyOf: undefined`, an optional value). */
  | 'maybe-undefined'
  /** The fields are an object literal with no `copyOf`. */
  | 'absent'
  /** The fields are not an object literal the analysis can read (a variable, a spread that may carry it). */
  | 'unknown';

export interface CreateSite {
  line: number;
  method: 'createSession' | 'openSession';
  /** The innermost named function around the site, or `<module>`. */
  fn: string;
  /** A call, with what its fields say of `copyOf`; or a use of the method that is not a call (bound, passed, stored). */
  use: CopyOf | 'reference' | 'untyped';
}

const METHODS = new Set(['createSession', 'openSession']);
const SEAM = 'libs/repositories/conversation/';
const OWNERS = new Set([
  'ConversationRepository',
  'MongoConversationRepository',
  'PgConversationRepository',
]);

const enclosingName = (node: ts.Node): string => {
  for (
    let at: ts.Node | undefined = node.parent;
    at !== undefined;
    at = at.parent
  ) {
    if ((ts.isMethodDeclaration(at) || ts.isFunctionDeclaration(at)) && at.name)
      return at.name.getText();
    if (
      (ts.isArrowFunction(at) || ts.isFunctionExpression(at)) &&
      ts.isVariableDeclaration(at.parent)
    )
      return at.parent.name.getText();
  }
  return '<module>';
};

export class ConversationCreateAnalysis {
  private readonly checker: ts.TypeChecker;

  constructor(
    private readonly program: ts.Program,
    private readonly src: string,
  ) {
    this.checker = program.getTypeChecker();
  }

  pathOf(fileName: string): string {
    return relative(this.src, fileName).split(sep).join('/');
  }

  /** Every file under `src` (the repository's package aside) that creates conversations, with its sites. */
  all(): Map<string, CreateSite[]> {
    const found = new Map<string, CreateSite[]>();
    for (const file of this.program.getSourceFiles()) {
      if (!file.fileName.startsWith(this.src) || file.isDeclarationFile)
        continue;
      const path = this.pathOf(file.fileName);
      if (path.startsWith(SEAM)) continue;
      const sites = this.sites(file);
      if (sites.length > 0) found.set(path, sites);
    }
    return found;
  }

  of(fileName: string): CreateSite[] {
    const file = this.program.getSourceFile(fileName);
    if (file === undefined)
      throw new Error(`${fileName} is not in the program`);
    return this.sites(file);
  }

  private sites(file: ts.SourceFile): CreateSite[] {
    const out: CreateSite[] = [];
    const visit = (node: ts.Node): void => {
      const found = this.repositoryMethod(node);
      if (found !== undefined) {
        const call =
          ts.isCallExpression(node.parent) && node.parent.expression === node
            ? node.parent
            : undefined;
        out.push({
          line:
            file.getLineAndCharacterOfPosition(node.getStart(file)).line + 1,
          method: found.method,
          fn: enclosingName(node),
          use: found.untyped
            ? 'untyped'
            : call === undefined
              ? 'reference'
              : this.copyOf(call.arguments[0]),
        });
      }
      ts.forEachChild(node, visit);
    };
    visit(file);
    return out;
  }

  /**
   * `x.createSession`, `x['openSession']` or `const { createSession } = x`, where `x` is a conversation repository; or
   * either name on an `any` value, which could be one (`untyped`).
   */
  private repositoryMethod(
    node: ts.Node,
  ): { method: CreateSite['method']; untyped: boolean } | undefined {
    let name: string | undefined;
    let target: ts.Node | undefined;
    if (ts.isBindingElement(node) && ts.isObjectBindingPattern(node.parent)) {
      const key = node.propertyName ?? node.name;
      name =
        ts.isIdentifier(key) || ts.isStringLiteralLike(key)
          ? key.text
          : ts.isComputedPropertyName(key)
            ? this.constantKey(key.expression)
            : undefined;
      target = node.parent;
    } else if (ts.isPropertyAccessExpression(node)) {
      name = node.name.text;
      target = node.expression;
    } else if (ts.isElementAccessExpression(node)) {
      // `x['createSession']`, or a key held in a constant (`x[method]`).
      name = this.constantKey(node.argumentExpression);
      target = node.expression;
    }
    if (name === undefined || target === undefined || !METHODS.has(name))
      return undefined;
    const type = this.checker.getTypeAtLocation(target);
    if ((type.flags & ts.TypeFlags.Any) !== 0)
      return { method: name as CreateSite['method'], untyped: true };
    // `repo?.createSession(...)`: the repository past the `undefined` or `null` it may be.
    const property = this.checker.getNonNullableType(type).getProperty(name);
    const owned = (property?.declarations ?? []).some((decl) => {
      const owner = decl.parent;
      return (
        (ts.isInterfaceDeclaration(owner) || ts.isClassDeclaration(owner)) &&
        this.isOwner(this.checker.getTypeAtLocation(owner))
      );
    });
    return owned
      ? { method: name as CreateSite['method'], untyped: false }
      : undefined;
  }

  /** The method name a key expression stands for: a string literal, or anything typed as one string literal. */
  private constantKey(key: ts.Expression): string | undefined {
    if (ts.isStringLiteralLike(key)) return key.text;
    const type = this.checker.getTypeAtLocation(key);
    return type.isStringLiteral() ? type.value : undefined;
  }

  /** A repository type, or one that extends or implements one (a subtype that redeclares the method still is one). */
  private isOwner(type: ts.Type, seen = new Set<ts.Type>()): boolean {
    if (seen.has(type)) return false;
    seen.add(type);
    const symbol = type.getSymbol();
    if (symbol !== undefined && OWNERS.has(symbol.getName())) return true;
    const bases = type.isClassOrInterface()
      ? this.checker.getBaseTypes(type)
      : [];
    // `getBaseTypes` gives what a class extends, not what it implements.
    const implemented = (symbol?.declarations ?? []).flatMap((decl) =>
      ts.isClassDeclaration(decl)
        ? (decl.heritageClauses ?? [])
            .filter(
              (clause) => clause.token === ts.SyntaxKind.ImplementsKeyword,
            )
            .flatMap((clause) =>
              clause.types.map((t) => this.checker.getTypeAtLocation(t)),
            )
        : [],
    );
    return [...bases, ...implemented].some((base) => this.isOwner(base, seen));
  }

  /** Whether a value of `type` can carry `copyOf`: any union member or intersection part, or an index signature, may. */
  private mayCarryCopyOf(type: ts.Type): boolean {
    if (
      (type.flags &
        (ts.TypeFlags.Any |
          ts.TypeFlags.Unknown |
          ts.TypeFlags.TypeParameter)) !==
      0
    )
      return true;
    if (type.isUnionOrIntersection())
      return type.types.some((part) => this.mayCarryCopyOf(part));
    return (
      type.getProperty('copyOf') !== undefined ||
      this.checker.getIndexInfoOfType(type, ts.IndexKind.String) !== undefined
    );
  }

  private copyOf(argument: ts.Expression | undefined): CopyOf {
    let fields = argument;
    // `{ … } as T`, `({ … })`, `{ … } satisfies T`: the literal inside is what is passed.
    while (
      fields !== undefined &&
      (ts.isAsExpression(fields) ||
        ts.isParenthesizedExpression(fields) ||
        ts.isSatisfiesExpression(fields))
    )
      fields = fields.expression;
    if (fields === undefined) return 'unknown';
    if (!ts.isObjectLiteralExpression(fields)) {
      // A value passed whole: absent only when its type has no `copyOf` at all.
      return this.mayCarryCopyOf(this.checker.getTypeAtLocation(fields))
        ? 'unknown'
        : 'absent';
    }
    let found: CopyOf = 'absent';
    for (const property of fields.properties) {
      if (ts.isSpreadAssignment(property)) {
        // A spread of anything that could carry `copyOf` leaves the answer open, unless a later `copyOf` decides it.
        if (
          this.mayCarryCopyOf(
            this.checker.getTypeAtLocation(property.expression),
          )
        )
          found = 'unknown';
        continue;
      }
      const key = property.name;
      const named =
        key === undefined
          ? undefined
          : ts.isIdentifier(key) || ts.isStringLiteralLike(key)
            ? key.text
            : ts.isComputedPropertyName(key) &&
                ts.isStringLiteralLike(key.expression)
              ? key.expression.text
              : null;
      // A computed key the analysis cannot read could be `copyOf`.
      if (named === null) {
        found = 'unknown';
        continue;
      }
      if (named !== 'copyOf') continue;
      const value = ts.isPropertyAssignment(property)
        ? property.initializer
        : ts.isShorthandPropertyAssignment(property)
          ? property.name
          : undefined;
      if (value === undefined) {
        found = 'unknown';
        continue;
      }
      // A type parameter is read as its constraint (`T extends string | undefined` may be undefined); none, as unknown.
      const raw = this.checker.getTypeAtLocation(value);
      const unconstrained =
        (raw.flags & ts.TypeFlags.TypeParameter) !== 0 &&
        this.checker.getBaseConstraintOfType(raw) === undefined;
      const type =
        (raw.flags & ts.TypeFlags.TypeParameter) !== 0
          ? (this.checker.getBaseConstraintOfType(raw) ?? raw)
          : raw;
      const mayBeUndefined =
        unconstrained ||
        (type.flags &
          (ts.TypeFlags.Undefined |
            ts.TypeFlags.Void |
            ts.TypeFlags.Null |
            ts.TypeFlags.Any |
            ts.TypeFlags.Unknown)) !==
          0 ||
        (type.isUnion() &&
          type.types.some(
            (t) =>
              (t.flags & (ts.TypeFlags.Undefined | ts.TypeFlags.Null)) !== 0,
          ));
      // `copyOf: undefined` names no source: the same as leaving it out.
      const onlyUndefined =
        (type.flags & (ts.TypeFlags.Undefined | ts.TypeFlags.Void)) !== 0;
      found = onlyUndefined
        ? 'absent'
        : mayBeUndefined
          ? 'maybe-undefined'
          : 'named';
    }
    return found;
  }
}
