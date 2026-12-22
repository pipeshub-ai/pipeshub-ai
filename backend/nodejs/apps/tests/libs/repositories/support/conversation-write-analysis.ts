/**
 * Finds, with the TypeScript compiler (program and type checker), where source files reach the conversation store:
 *
 * - references: a conversation model reached in any form (named, default, namespace, aliased or re-exported import;
 *   `require` or `import()` of a schema module; `mongoose.model('<name>')`, `mongoose.models.<name>`; a raw
 *   `collection('<collection>')`), or a conversation table named in a string;
 * - writes: a write-capable call on anything typed as a conversation model, query or document (so aliases, loop
 *   variables over a list of models and query chains are seen through the type checker), on a model's `collection`,
 *   on a raw conversation collection, a model handed to a batching helper, an aggregation `$merge`/`$out` into a
 *   conversation collection, and SQL that writes a conversation table (any case, quoted or not, with or without the
 *   schema, constant template parts folded).
 *
 * Out of sight by construction: a collection or table name computed at run time from data. Such writers are listed
 * by hand (`dynamic`), and the runtime write guard (`tests/helpers/conversation-write-guard-global.ts`) covers the
 * MongoDB side in every test run.
 */
import ts from 'typescript';
import { dirname, join, relative, sep } from 'path';
import {
  CONVERSATION_COLLECTIONS,
  CONVERSATION_MODEL_NAMES,
  CONVERSATION_SCHEMA_MODULES,
  CONVERSATION_TABLES,
} from './conversation-stores';

export interface Site {
  line: number;
  what: string;
}

export interface FileFindings {
  references: Site[];
  writes: Site[];
}

const WRITE_METHODS = new Set([
  'insertMany',
  'insertOne',
  'insert',
  'create',
  'updateOne',
  'updateMany',
  'update',
  'replaceOne',
  'findOneAndUpdate',
  'findByIdAndUpdate',
  'findOneAndReplace',
  'findOneAndDelete',
  'findByIdAndDelete',
  'findOneAndRemove',
  'findByIdAndRemove',
  'deleteOne',
  'deleteMany',
  'remove',
  'bulkWrite',
  'bulkSave',
  'save',
  'drop',
  'rename',
  'initializeOrderedBulkOp',
  'initializeUnorderedBulkOp',
]);

/** Callees that write the model handed to them as an argument. */
const MODEL_TAKING_WRITERS = /^(?:insert|update|create\w*|write\w*|bulk\w*)$/;

const DOC_INTERFACES =
  /\b(?:IChatSessionDocument|IChatSession|IChatSessionMessageDocument|IChatSessionMessage|ICitation|IChatAnswerClosure|IConversation|IAgentConversationDocument|IAgentConversation)\b/;

const lower = (s: string): string => s.toLowerCase();
const COLLECTION_NAMES = new Set(CONVERSATION_COLLECTIONS.map(lower));
const MODEL_NAMES = new Set<string>(CONVERSATION_MODEL_NAMES);
const TABLES = CONVERSATION_TABLES.join('|');

const TABLE = `(?:"?conversation"?\\s*\\.\\s*)?"?(?:${TABLES})"?(?![\\w])`;
/**
 * SQL that writes a conversation table: any case, optional schema, optional quotes, spread over lines, any target of a
 * `TRUNCATE` list. An `UPDATE` counts only with its `SET`, so prose that says "update chat_sessions" is not a write.
 * Run it on `sqlText`.
 */
export const SQL_WRITE = new RegExp(
  `\\b(?:(?:insert\\s+into|delete\\s+from|merge\\s+into|copy)\\s+(?:only\\s+)?${TABLE}|truncate(?:\\s+table)?\\s+(?:(?:only\\s+)?[\\w."]+\\s*\\*?\\s*,\\s*)*(?:only\\s+)?${TABLE}|update\\s+(?:only\\s+)?${TABLE}(?:\\s+(?:as\\s+)?(?!set\\b)(?:\\w+|"(?:[^"]|"")+"))?\\s+set\\b)`,
  'i',
);
/** A conversation table named in a string (a qualified `citations`, or any other table by its own name). */
const SQL_TABLE = new RegExp(`(?:"?conversation"?\\s*\\.\\s*"?(?:${TABLES})\\b)|\\b(?:chat_sessions|chat_session_members|chat_messages|answer_closures)\\b`, 'i');
/**
 * SQL as the server reads it for matching: comments removed and each quoted literal emptied, in one left-to-right pass
 * that also steps over double-quoted identifiers, so a comment marker inside a literal (`'--'`), a quote inside a
 * comment or an apostrophe inside an identifier (`"owner's"`) is read as the server reads it.
 */
/** The dollar-quote delimiter that starts at `i`, if one does (`$1`, a parameter, is not one). */
const dollarQuote = (text: string, i: number): string | undefined =>
  text[i] === '$' && !/[\w$]/.test(text[i - 1] ?? '') ? /^\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$/.exec(text.slice(i))?.[0] : undefined;

export const sqlText = (text: string): string => {
  let out = '';
  for (let i = 0; i < text.length; ) {
    if (text.startsWith('--', i)) {
      const end = text.indexOf('\n', i);
      i = end < 0 ? text.length : end;
      out += ' ';
    } else if (text.startsWith('/*', i)) {
      const end = text.indexOf('*/', i + 2);
      i = end < 0 ? text.length : end + 2;
      out += ' ';
    } else if (text[i] === '"') {
      // A quoted identifier is kept as written (a table may be named so); a doubled quote stays inside it.
      let j = i + 1;
      while (j < text.length && !(text[j] === '"' && text[j + 1] !== '"')) j += text[j] === '"' ? 2 : 1;
      out += text.slice(i, j + 1);
      i = j + 1;
    } else if (dollarQuote(text, i) !== undefined) {
      // A dollar-quoted literal (`$$…$$`, `$tag$…$tag$`): its body is skipped whole, quotes and all, unless it is the
      // code of a `DO` block, which the server runs: that body is read as SQL too.
      const tag = dollarQuote(text, i)!;
      const end = text.indexOf(tag, i + tag.length);
      const body = text.slice(i + tag.length, end < 0 ? text.length : end);
      i = end < 0 ? text.length : end + tag.length;
      out += /\bdo(?:\s+language\s+\w+)?\s*$/i.test(out) ? ` ${sqlText(body)} ` : "''";
    } else if (text[i] === "'") {
      // A doubled quote is one quote inside the literal.
      let j = i + 1;
      while (j < text.length && !(text[j] === "'" && text[j + 1] !== "'")) j += text[j] === "'" ? 2 : 1;
      i = j + 1;
      out += "''";
    } else {
      out += text.charAt(i);
      i += 1;
    }
  }
  return out;
};

/** A string that names a conversation collection, alone or as a `<db>.<collection>` namespace (names are case-sensitive). */
const COLLECTION_STRING = new RegExp(`^(?:[\\w-]+\\.)?(?:${CONVERSATION_COLLECTIONS.join('|')})$`);
/**
 * `citations` and `conversations` are also ordinary words and field names, so alone they count as a collection only
 * where a collection is expected (a command, a namespace, `collection(...)`); as a `<db>.<name>` namespace, anywhere.
 */
const ORDINARY_WORDS = new Set(['citations', 'conversations']);
const namesCollectionAnywhere = (text: string): boolean => COLLECTION_STRING.test(text) && !ORDINARY_WORDS.has(text);
/** Driver commands that write the collection their value names. */
const WRITE_COMMANDS = new Set(['insert', 'update', 'delete', 'findAndModify', 'findandmodify', 'drop', 'renameCollection', 'create']);
/** Builder methods of an aggregation that write its output somewhere. */
const AGGREGATE_WRITES = new Set(['append', 'out']);

const isSchemaModule = (fileName: string): boolean => {
  const normal = fileName.split(sep).join('/');
  return CONVERSATION_SCHEMA_MODULES.some((m) => normal.endsWith(`/src/${m}`));
};

export class ConversationWriteAnalysis {
  readonly program: ts.Program;
  private readonly checker: ts.TypeChecker;

  /**
   * `src`: the source root; `extra`: in-memory files (path → text) added to the program, for fixtures. A fixture path
   * should sit under `src` so imports resolve as they would for real code.
   */
  constructor(
    private readonly src: string,
    tsconfig: string,
    extra: Record<string, string> = {},
  ) {
    const parsed = ts.getParsedCommandLineOfConfigFile(tsconfig, { noEmit: true }, {
      ...ts.sys,
      onUnRecoverableConfigFileDiagnostic: (d) => {
        throw new Error(ts.flattenDiagnosticMessageText(d.messageText, '\n'));
      },
    });
    if (parsed === undefined) throw new Error(`cannot read ${tsconfig}`);
    const options = { ...parsed.options, noEmit: true, skipLibCheck: true, incremental: false, composite: false };
    const host = ts.createCompilerHost(options, true);
    const virtual = new Map(Object.entries(extra));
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
    const roots = parsed.fileNames.filter((f) => f.startsWith(src)).concat([...virtual.keys()]);
    this.program = ts.createProgram({ rootNames: roots, options, host });
    this.checker = this.program.getTypeChecker();
  }

  /** Path relative to `src`, with forward slashes. */
  pathOf(fileName: string): string {
    return relative(this.src, fileName).split(sep).join('/');
  }

  /** Every file under `src` that references or writes the conversation store. */
  all(): Map<string, FileFindings> {
    const found = new Map<string, FileFindings>();
    for (const file of this.program.getSourceFiles()) {
      if (!file.fileName.startsWith(this.src) || file.isDeclarationFile) continue;
      const findings = this.file(file);
      if (findings.references.length + findings.writes.length > 0) {
        found.set(this.pathOf(file.fileName), findings);
      }
    }
    return found;
  }

  /** The findings of one file of the program. */
  of(fileName: string): FileFindings {
    const file = this.program.getSourceFile(fileName);
    if (file === undefined) throw new Error(`${fileName} is not in the program`);
    return this.file(file);
  }

  private file(file: ts.SourceFile): FileFindings {
    const references: Site[] = [];
    const writes: Site[] = [];
    const at = (node: ts.Node, what: string, into: Site[]): void => {
      into.push({ line: file.getLineAndCharacterOfPosition(node.getStart(file)).line + 1, what });
    };
    if (isSchemaModule(file.fileName)) return { references, writes };
    const visit = (node: ts.Node): void => {
      this.reference(node, (what) => at(node, what, references));
      this.write(node, (what) => at(node, what, writes));
      ts.forEachChild(node, visit);
    };
    visit(file);
    return { references, writes };
  }

  // ---- references

  private reference(node: ts.Node, found: (what: string) => void): void {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) {
      const clause = ts.isImportDeclaration(node) ? node.importClause : undefined;
      if (clause?.isTypeOnly === true) return;
      if (ts.isExportDeclaration(node) && node.isTypeOnly) return;
      const spec = node.moduleSpecifier;
      if (spec === undefined || !ts.isStringLiteral(spec)) return;
      const target = this.resolvedModule(spec);
      if (target === undefined) return;
      if (!isSchemaModule(target)) {
        // Through a module that re-exports a model: the names resolve, past every re-export, to the model itself.
        const targetModule = this.checker.getSymbolAtLocation(spec);
        const names = clause
          ? this.importedModelNames(clause, true)
          : ts.isExportDeclaration(node) && node.exportClause && ts.isNamedExports(node.exportClause)
            ? node.exportClause.elements.filter((e) => !e.isTypeOnly && ts.isIdentifier(e.name) && this.isModelValue(e.name)).map((e) => e.name.text)
            : // `export * from` or `export * as ns from` a module that carries a model, however deep
              ts.isExportDeclaration(node) && !node.isTypeOnly && targetModule && this.moduleExportsModel(targetModule, node, new Set())
              ? [node.exportClause && ts.isNamespaceExport(node.exportClause) ? `* as ${node.exportClause.name.text}` : '*']
              : [];
        if (names.length > 0) found(`import of a conversation model through ${spec.text} (${names.join(', ')})`);
        return;
      }
      const names = clause ? this.importedModelNames(clause) : ['(re-export)'];
      if (ts.isExportDeclaration(node) || names.length > 0) found(`import of a conversation model (${names.join(', ')})`);
      return;
    }
    if (ts.isImportEqualsDeclaration(node) && ts.isExternalModuleReference(node.moduleReference)) {
      const target = this.resolvedModule(node.moduleReference.expression);
      if (target !== undefined && isSchemaModule(target)) found('import = require of a conversation schema');
      return;
    }
    if (ts.isCallExpression(node)) {
      const modulePath = this.requiredModule(node);
      if (modulePath !== undefined && isSchemaModule(modulePath)) found('require or import() of a conversation schema');
      const name = this.modelLookup(node);
      if (name !== undefined) found(`model looked up by name: ${name}`);
      const collection = this.rawCollection(node);
      if (collection !== undefined) found(`raw collection: ${collection}`);
      return;
    }
    if (ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node)) {
      const name = this.modelLookup(node);
      if (name !== undefined) found(`model looked up by name: ${name}`);
      return;
    }
    if (this.isWholeString(node)) {
      const text = this.constantText(node);
      if (text === undefined) return;
      if (SQL_TABLE.test(sqlText(text)) && !SQL_WRITE.test(sqlText(text))) found('conversation table named in a string');
      if (namesCollectionAnywhere(text.trim())) found(`conversation collection named in a string: ${text.trim()}`);
    }
  }

  /** Whether the module a namespace import names exports a conversation model value. */
  private exportsModel(id: ts.Identifier): boolean {
    const symbol = this.checker.getSymbolAtLocation(id);
    const module = symbol && symbol.flags & ts.SymbolFlags.Alias ? this.checker.getAliasedSymbol(symbol) : symbol;
    return module !== undefined && this.moduleExportsModel(module, id, new Set());
  }

  /** Whether `module` exports a conversation model value, directly or inside a namespace it exports (`export * as`). */
  private moduleExportsModel(module: ts.Symbol, at: ts.Node, seen: Set<ts.Symbol>): boolean {
    if (!(module.flags & ts.SymbolFlags.Module) || seen.has(module)) return false;
    seen.add(module);
    return [...this.runtimeExports(module, new Set())].some((value) =>
      value.flags & ts.SymbolFlags.Module
        ? this.moduleExportsModel(value, at, seen)
        : (value.flags & ts.SymbolFlags.Value) !== 0 && this.isModelType(this.checker.getTypeOfSymbolAtLocation(value, at)),
    );
  }

  /**
   * What a module gives at run time, resolved to the symbols themselves: its own exports and named re-exports (a
   * type-only one gives nothing), and through each value `export * from` what that module gives at run time. A symbol
   * that reaches it only through an `export type *`, however many stars down, gives no value.
   */
  private runtimeExports(module: ts.Symbol, seen: Set<ts.Symbol>): Set<ts.Symbol> {
    const out = new Set<ts.Symbol>();
    if (seen.has(module)) return out;
    seen.add(module);
    const own = module.declarations ?? [];
    // A file module, or a `namespace` declared inside one: an export is its own when it is written inside it.
    const inside = (d: ts.Declaration): boolean =>
      own.some((m) => m.getSourceFile() === d.getSourceFile() && (ts.isSourceFile(m) || (d.pos >= m.pos && d.end <= m.end)));
    const files = new Set(own.filter(ts.isSourceFile));
    for (const e of this.checker.getExportsOfModule(module)) {
      const declarations = e.declarations ?? [];
      // Only what this module itself declares or names; a star-exported symbol is counted through its star below.
      if (!declarations.some(inside)) continue;
      if (declarations.some((d) => ts.isTypeOnlyImportOrExportDeclaration(d))) continue;
      out.add(e.flags & ts.SymbolFlags.Alias ? this.checker.getAliasedSymbol(e) : e);
    }
    for (const file of files)
      for (const statement of file.statements) {
        if (!ts.isExportDeclaration(statement) || statement.exportClause || statement.isTypeOnly) continue;
        const target = statement.moduleSpecifier && this.checker.getSymbolAtLocation(statement.moduleSpecifier);
        if (target) for (const value of this.runtimeExports(target, seen)) out.add(value);
      }
    return out;
  }

  /** Whether `id` names, past any re-export, a conversation model value (not a type). */
  private isModelValue(id: ts.Identifier): boolean {
    const symbol = this.checker.getSymbolAtLocation(id);
    if (symbol === undefined) return false;
    const aliased = symbol.flags & ts.SymbolFlags.Alias ? this.checker.getAliasedSymbol(symbol) : symbol;
    return (aliased.flags & ts.SymbolFlags.Value) !== 0 && this.isModelType(this.checker.getTypeOfSymbolAtLocation(aliased, id));
  }

  /** `throughOtherModule`: a namespace import counts only when the module it names exports a model. */
  private importedModelNames(clause: ts.ImportClause, throughOtherModule = false): string[] {
    const names: string[] = [];
    const add = (id: ts.Identifier): void => {
      if (this.isModelValue(id)) names.push(id.text);
    };
    if (clause.name) add(clause.name);
    const bindings = clause.namedBindings;
    if (bindings && ts.isNamespaceImport(bindings) && (!throughOtherModule || this.exportsModel(bindings.name)))
      names.push(`* as ${bindings.name.text}`);
    if (bindings && ts.isNamedImports(bindings)) {
      for (const element of bindings.elements) if (!element.isTypeOnly) add(element.name);
    }
    return names;
  }

  // ---- writes

  private write(node: ts.Node, found: (what: string) => void): void {
    // A write method read off a conversation model, query, document or collection, called or not (`.bind`,
    // `Reflect.apply`, an element access by a constant name). A type position (`typeof X.updateOne`) is no expression.
    const method = this.accessedMethod(node);
    if (method !== undefined) {
      const owner = (node as ts.PropertyAccessExpression | ts.ElementAccessExpression).expression;
      if (WRITE_METHODS.has(method)) {
        const target = this.conversationTarget(owner);
        if (target !== undefined) found(`${method} on ${target}`);
      } else if (AGGREGATE_WRITES.has(method) && ts.isCallExpression(node.parent) && node.parent.expression === node) {
        const target = this.conversationTarget(owner);
        const into = node.parent.arguments.map((a) => this.constantText(a)).find((t) => t !== undefined && COLLECTION_NAMES.has(lower(t)));
        if (into !== undefined || (target !== undefined && this.isAggregate(owner))) {
          found(`aggregation ${method} ${into !== undefined ? `into ${into}` : `on ${String(target)}`}`);
        }
      }
    }
    if (ts.isBindingElement(node)) {
      const key = node.propertyName ?? node.name;
      const holder = node.parent.parent;
      if ((ts.isIdentifier(key) || ts.isStringLiteralLike(key)) && WRITE_METHODS.has(key.text) && ts.isVariableDeclaration(holder) && holder.initializer) {
        const target = this.conversationTarget(holder.initializer);
        if (target !== undefined) found(`${key.text} taken off ${target}`);
      }
      return;
    }
    if (ts.isCallExpression(node)) {
      const callee = node.expression;
      const name = ts.isPropertyAccessExpression(callee)
        ? callee.name.text
        : ts.isIdentifier(callee)
          ? callee.text
          : undefined;
      if (name !== undefined && MODEL_TAKING_WRITERS.test(name)) {
        for (const arg of node.arguments) {
          const target = this.conversationTarget(arg);
          if (target !== undefined && target.startsWith('model')) found(`${target} handed to ${name}`);
        }
      }
      if (name === 'dropCollection' || name === 'renameCollection') {
        const named = node.arguments.map((a) => this.constantText(a)).find((t) => t !== undefined && COLLECTION_STRING.test(t));
        if (named !== undefined) found(`${name} ${named}`);
      }
      return;
    }
    if (ts.isPropertyAssignment(node) || ts.isShorthandPropertyAssignment(node)) {
      const key = ts.isIdentifier(node.name) || ts.isStringLiteral(node.name) ? node.name.text : '';
      const value = ts.isPropertyAssignment(node) ? node.initializer : node.name;
      if (key === '$merge' || key === '$out') {
        const into = this.pipelineTarget(value);
        if (into !== undefined && COLLECTION_NAMES.has(lower(into))) found(`aggregation ${key} into ${into}`);
        return;
      }
      const named = this.constantText(value);
      if (named === undefined || !COLLECTION_STRING.test(named)) return;
      // A driver command (`{ delete: 'chatSessions', ... }`) or a client bulk write's namespace (`<db>.chatSessions`).
      if (WRITE_COMMANDS.has(key)) found(`command ${key} on ${named}`);
      if (key === 'namespace' || key === 'ns') found(`bulk write to ${named}`);
      return;
    }
    if (this.isWholeString(node)) {
      const text = this.constantText(node);
      // Every write head, each naming its table, so a reader of the findings can tell which tables it writes (a
      // statement can write more than one: `WITH c AS (DELETE FROM a …) DELETE FROM b …`).
      const sql = text === undefined ? '' : sqlText(text);
      for (const write of sql.matchAll(new RegExp(SQL_WRITE.source, 'gi'))) found(`SQL write: ${write[0].replace(/\s+/g, ' ')}`);
    }
  }

  /** The method name a property or constant element access reads, if any. */
  private accessedMethod(node: ts.Node): string | undefined {
    if (ts.isPropertyAccessExpression(node)) return node.name.text;
    if (ts.isElementAccessExpression(node)) return this.constantText(node.argumentExpression);
    return undefined;
  }

  private isAggregate(expression: ts.Expression): boolean {
    const text = this.checker.typeToString(this.checker.getTypeAtLocation(expression));
    return text.startsWith('Aggregate<');
  }

  /** A string expression read whole: a literal, a template or a `+` concatenation, not a part of a larger one. */
  private isWholeString(node: ts.Node): boolean {
    if (this.isModuleSpecifier(node)) return false;
    const stringy =
      ts.isStringLiteralLike(node) ||
      ts.isTemplateExpression(node) ||
      (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.PlusToken);
    if (!stringy) return false;
    const parent = node.parent as ts.Node | undefined;
    if (parent === undefined) return true;
    if (ts.isTemplateSpan(parent)) return false;
    if (ts.isParenthesizedExpression(parent)) return !this.isWholeString(parent.parent) && !ts.isBinaryExpression(parent.parent);
    return !(ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.PlusToken);
  }

  private pipelineTarget(value: ts.Expression): string | undefined {
    const direct = this.constantText(value);
    if (direct !== undefined) return direct;
    if (ts.isObjectLiteralExpression(value)) {
      for (const p of value.properties) {
        if (!ts.isPropertyAssignment(p) || !(ts.isIdentifier(p.name) || ts.isStringLiteralLike(p.name))) continue;
        if (p.name.text === 'into' || p.name.text === 'coll') {
          const into = this.pipelineTarget(p.initializer);
          if (into !== undefined) return into;
        }
      }
    }
    return undefined;
  }

  /** What conversation store an expression stands for, if any: a model, a query or document of one, a raw collection. */
  private conversationTarget(expression: ts.Expression): string | undefined {
    const e = this.unwrap(expression);
    // `Model.collection` and a raw `collection('<conversation collection>')`.
    if (ts.isPropertyAccessExpression(e) && e.name.text === 'collection') {
      const owner = this.conversationTarget(e.expression);
      if (owner !== undefined) return `${owner}.collection`;
    }
    if (ts.isCallExpression(e)) {
      const raw = this.rawCollection(e);
      if (raw !== undefined) return `raw collection ${raw}`;
    }
    const lookup = this.modelLookup(e);
    if (lookup !== undefined) return `model ${lookup}`;
    if (ts.isIdentifier(e)) {
      const origin = this.identifierOrigin(e);
      if (origin !== undefined) return origin;
    }
    const type = this.checker.getTypeAtLocation(e);
    if (type.flags & ts.TypeFlags.Any) return undefined;
    if (this.isModelType(type)) return `model (${this.checker.typeToString(type).slice(0, 60)})`;
    const bare = this.checker.getNonNullableType(type);
    const text = this.checker.typeToString(bare, undefined, ts.TypeFormatFlags.NoTruncation);
    // A document (it can `save`) or a query (it can `exec`) of a conversation model.
    const live = ['save', 'exec'].some((p) => this.checker.getPropertyOfType(this.checker.getApparentType(bare), p) !== undefined);
    if (DOC_INTERFACES.test(text) && live) return `query or document (${text.slice(0, 60)})`;
    return undefined;
  }

  /** An identifier bound to `require`/`import()` of a schema module, or to a raw conversation collection. */
  private identifierOrigin(id: ts.Identifier): string | undefined {
    const symbol = this.checker.getSymbolAtLocation(id);
    const declaration = symbol?.valueDeclaration ?? symbol?.declarations?.[0];
    if (declaration === undefined) return undefined;
    if (ts.isBindingElement(declaration)) {
      const pattern = declaration.parent;
      const holder = pattern.parent;
      if (ts.isVariableDeclaration(holder) && holder.initializer) {
        const init = this.unwrap(holder.initializer);
        if (ts.isCallExpression(init)) {
          const target = this.requiredModule(init);
          const property = (declaration.propertyName ?? declaration.name) as ts.Node;
          if (target !== undefined && isSchemaModule(target) && ts.isIdentifier(property)) {
            return `model ${property.text} (required)`;
          }
        }
      }
    }
    if (ts.isVariableDeclaration(declaration) && declaration.initializer && ts.isCallExpression(this.unwrap(declaration.initializer))) {
      const call = this.unwrap(declaration.initializer) as ts.CallExpression;
      const raw = this.rawCollection(call);
      if (raw !== undefined) return `raw collection ${raw}`;
      const name = this.modelLookup(call);
      if (name !== undefined) return `model ${name}`;
    }
    return undefined;
  }

  /** `mongoose.model('<name>')`, `connection.model('<name>')`, `mongoose.models.<name>`, `models['<name>']`. */
  private modelLookup(node: ts.Node): string | undefined {
    const e = ts.isExpression(node) ? this.unwrap(node) : node;
    if (ts.isCallExpression(e) && e.arguments.length >= 1) {
      const callee = e.expression;
      const name = ts.isPropertyAccessExpression(callee) ? callee.name.text : ts.isIdentifier(callee) ? callee.text : '';
      if (name === 'model') {
        const value = this.constantText(e.arguments[0]!);
        if (value !== undefined && MODEL_NAMES.has(value)) return value;
      }
      return undefined;
    }
    if (ts.isPropertyAccessExpression(e) && MODEL_NAMES.has(e.name.text)) {
      const owner = this.unwrap(e.expression);
      if (ts.isPropertyAccessExpression(owner) ? owner.name.text === 'models' : ts.isIdentifier(owner) && owner.text === 'models') {
        return e.name.text;
      }
    }
    if (ts.isElementAccessExpression(e)) {
      const owner = this.unwrap(e.expression);
      const value = this.constantText(e.argumentExpression);
      if (value !== undefined && MODEL_NAMES.has(value) && (ts.isPropertyAccessExpression(owner) ? owner.name.text === 'models' : ts.isIdentifier(owner) && owner.text === 'models')) {
        return value;
      }
    }
    return undefined;
  }

  /** `<anything>.collection('<conversation collection>')`, the name folded from constants, any case. */
  private rawCollection(call: ts.CallExpression): string | undefined {
    const callee = call.expression;
    const name = ts.isPropertyAccessExpression(callee) ? callee.name.text : ts.isIdentifier(callee) ? callee.text : '';
    if (name !== 'collection' || call.arguments.length === 0) return undefined;
    const value = this.constantText(call.arguments[0]!);
    return value !== undefined && COLLECTION_NAMES.has(lower(value)) ? value : undefined;
  }

  private requiredModule(call: ts.CallExpression): string | undefined {
    const isRequire = ts.isIdentifier(call.expression) && call.expression.text === 'require';
    const isImport = call.expression.kind === ts.SyntaxKind.ImportKeyword;
    if (!(isRequire || isImport) || call.arguments.length === 0) return undefined;
    const arg = call.arguments[0]!;
    return ts.isStringLiteralLike(arg) ? this.resolvedModule(arg, call.getSourceFile()) : undefined;
  }

  private resolvedModule(spec: ts.Expression, file: ts.SourceFile = spec.getSourceFile()): string | undefined {
    if (!ts.isStringLiteralLike(spec)) return undefined;
    const resolved = ts.resolveModuleName(spec.text, file.fileName, this.program.getCompilerOptions(), ts.sys);
    if (resolved.resolvedModule) return resolved.resolvedModule.resolvedFileName;
    // A path relative to a fixture that is not on disk.
    return spec.text.startsWith('.') ? `${join(dirname(file.fileName), spec.text)}.ts` : undefined;
  }

  /** A mongoose `Model` of a conversation document, or a union holding one (a loop over a list of models). */
  private isModelType(type: ts.Type): boolean {
    const parts = type.isUnion() ? type.types : [type];
    return parts.some((t) => {
      const symbol = t.aliasSymbol ?? t.getSymbol();
      if (symbol?.name !== 'Model') return false;
      const args = t.aliasTypeArguments ?? this.checker.getTypeArguments(t as ts.TypeReference);
      const first = args[0];
      return first !== undefined && DOC_INTERFACES.test(this.checker.typeToString(first));
    });
  }

  /** A string that names a module (import, export, require, `import()`), not data. */
  private isModuleSpecifier(node: ts.Node): boolean {
    const parent = node.parent as ts.Node | undefined;
    if (parent === undefined) return false;
    if (ts.isImportDeclaration(parent) || ts.isExportDeclaration(parent) || ts.isExternalModuleReference(parent)) return true;
    return ts.isCallExpression(parent) && this.requiredModule(parent) !== undefined;
  }

  private unwrap(e: ts.Expression): ts.Expression {
    let current = e;
    for (;;) {
      if (ts.isParenthesizedExpression(current) || ts.isNonNullExpression(current) || ts.isAsExpression(current) || ts.isTypeAssertionExpression(current) || ts.isSatisfiesExpression(current)) {
        current = current.expression;
      } else if (ts.isAwaitExpression(current)) {
        current = current.expression;
      } else {
        return current;
      }
    }
  }

  /**
   * The text of a string expression from constants: literals, `+`, templates, and `const` identifiers with such an
   * initializer. A part that is not constant becomes a placeholder, so the rest of an SQL statement still reads.
   */
  private constantText(node: ts.Node, depth = 0): string | undefined {
    if (depth > 8) return undefined;
    if (ts.isStringLiteralLike(node)) return node.text;
    if (ts.isTemplateExpression(node)) {
      return (
        node.head.text +
        node.templateSpans.map((s) => (this.constantText(s.expression, depth + 1) ?? '__dynamic__') + s.literal.text).join('')
      );
    }
    if (ts.isParenthesizedExpression(node)) return this.constantText(node.expression, depth + 1);
    if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.PlusToken) {
      const left = this.constantText(node.left, depth + 1);
      const right = this.constantText(node.right, depth + 1);
      if (left === undefined && right === undefined) return undefined;
      return (left ?? '__dynamic__') + (right ?? '__dynamic__');
    }
    if (ts.isPropertyAccessExpression(node)) {
      // A table or collection name kept in a constant object (`T.messages`).
      const declaration = this.checker.getSymbolAtLocation(node)?.valueDeclaration;
      return declaration && ts.isPropertyAssignment(declaration) ? this.constantText(declaration.initializer, depth + 1) : undefined;
    }
    if (ts.isIdentifier(node)) {
      const symbol = this.checker.getSymbolAtLocation(node);
      const declaration = symbol?.valueDeclaration;
      if (declaration && ts.isVariableDeclaration(declaration) && declaration.initializer && ts.getCombinedNodeFlags(declaration) & ts.NodeFlags.Const) {
        return this.constantText(declaration.initializer, depth + 1);
      }
    }
    return undefined;
  }
}
