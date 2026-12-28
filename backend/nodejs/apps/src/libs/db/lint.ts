/**
 * Rules for SQL that goes through the unit of work. `lintSql` runs on every statement at runtime; `scanSource`
 * is the CI scan over TypeScript files that use this module.
 */

export const TAG_RE =
  /\/\*\s*pipeshub:([a-z][a-z0-9_]*\.[a-zA-Z][a-zA-Z0-9_]*)\s*\*\//;

export function sqlTag(text: string): string | undefined {
  return TAG_RE.exec(text)?.[1];
}

// What the server reads as one piece, left to right: comments, strings (E'..' with its backslashes, also where it goes on after a line
// break), dollar-quoted text and quoted names.
const E_BODY = String.raw`'(?:[^'\\]|\\[\s\S]|'')*'`;
const NEXT_LINE = String.raw`[ \t\f\v]*(?:--[^\n\r]*)?[\n\r](?:[ \t\n\r\f\v]|--[^\n\r]*[\n\r])*`;
const NOT_IN_NAME = String.raw`(?<![\w$\u0080-\uffff])`;
const PIECES = new RegExp(
  [
    String.raw`/\*[\s\S]*?\*/|--[^\n\r]*`,
    String.raw`${NOT_IN_NAME}(\$(?:[A-Za-z_\u0080-\uffff][\w\u0080-\uffff]*)?\$)[\s\S]*?\1`,
    `${NOT_IN_NAME}[eE]${E_BODY}(?:${NEXT_LINE}${E_BODY})*`,
    `'(?:[^']|'')*'|"(?:[^"]|"")*"`,
  ].join('|'),
  'g',
);

/** Blank out comments and quoted text so keywords inside them do not match. */
export function stripSql(text: string): string {
  return text.replace(PIECES, (piece) => {
    // comments nest on the server, not here: such a text is refused, as no statement starts like this
    if (piece.startsWith('/*')) return piece.includes('/*', 2) ? ';/*' : ' ';
    if (piece.startsWith('--')) return ' ';
    return piece.startsWith('"') ? ' "" ' : "''"; // SET"x" is SET "x"
  });
}

// The statements a unit runs. Anything else (DO, ALTER, CREATE FUNCTION, CALL, LOAD ..) can change a setting without naming it.
const ALLOWED =
  /^(?:(?:select|show|insert|update|delete|merge|with|values|explain|analyze|lock|set|create\s+(?:(?:global|local)\s+)?temp(?:orary)?\s+table)\b|\()/i;
const SET = /^set\s+local\s+([a-z_]\w*(?:\.\w+)*)\s*(?:=|to\b)/i;
const SET_CONFIG =
  /\bset_config\b(?:\s*\(\s*'([\w.]+)'\s*,(\s*(?:\$\d+(?:::\w+)?|'[^']*')\s*,\s*true\s*\))?)?/gi;
// The unit's own settings, and the one that changes how the server reads a string.
const OWN_SETTING =
  /^(?:app\..*|role|session_authorization|standard_conforming_strings)$/i;
// A name spelled in escapes, the view whose UPDATE is a SET, and the functions that run a text as SQL. Refused wherever they stand.
const HIDES_A_SETTING =
  /\bu&"|\b(?:pg_settings|query_to_xml\w*|ts_stat|ts_rewrite)\b/i;
const OWN_BINDINGS =
  'the org, user, request and role bindings belong to the unit prologue';
const PLAIN_NAME = 'a setting is changed only by its plain name';
const HIDDEN_NAME =
  'pg_settings, query_to_xml, ts_stat, ts_rewrite and U&".." may not stand in a statement of a unit';
const LASTS =
  "a setting lasts only as long as the unit: set_config('name', value, true)";

/** Why a unit may not change the setting; undefined is a name that is not written in plain letters. */
function settingProblem(name: string | undefined): string | undefined {
  if (name === undefined) return PLAIN_NAME;
  return OWN_SETTING.test(name) ? OWN_BINDINGS : undefined;
}

const STATEMENT_RULES: Array<[RegExp, string]> = [
  [
    /^\s*SET\s+(?!LOCAL\b)/i,
    'session SET (use the unit of work; only set_config(..., true) is allowed)',
  ],
  [/^\s*RESET\b/i, 'RESET changes session state'],
  [/^\s*DECLARE\b/i, 'cursors are banned (use keyset pagination)'],
  [/^\s*LISTEN\b|^\s*UNLISTEN\b/i, 'LISTEN is banned'],
  [
    /^\s*(PREPARE|EXECUTE|DEALLOCATE)\b/i,
    'SQL-level PREPARE/EXECUTE/DEALLOCATE are banned',
  ],
  [/^\s*DISCARD\b/i, 'DISCARD is banned'],
  [
    /^\s*(BEGIN|COMMIT|END|ROLLBACK|ABORT|START\s+TRANSACTION|PREPARE\s+TRANSACTION)\b/i,
    'transaction control belongs to the unit of work',
  ],
];

const ANYWHERE_RULES: Array<[RegExp, string]> = [
  [/\bSET\s+LOCAL\s+(app\.|role\b|session_authorization\b)/i, OWN_BINDINGS],
  [/\bWITH\s+HOLD\b/i, 'WITH HOLD cursors are banned'],
  [
    /\bset_config\s*\([^)]*,\s*false\s*\)/i,
    'set_config(..., false) is session-scoped; use true',
  ],
  [
    /\bpg_(try_)?advisory_xact_lock(_shared)?\s*\(\s*(7340|7341|7350)\b/i,
    'advisory lock classes 7340, 7341 and 7350 belong to the kernel',
  ],
  [
    /\bpg_(try_)?advisory_(lock|unlock)(_shared|_all)?\s*\(/i,
    'session advisory locks are banned; use the xact forms',
  ],
];

export function lintSql(text: string): string[] {
  const problems: string[] = [];
  const stripped = stripSql(text);
  for (const stmt of stripped.split(';')) {
    for (const [re, msg] of STATEMENT_RULES)
      if (re.test(stmt)) problems.push(msg);
    const start = stmt.trim();
    if (start && !ALLOWED.test(start))
      problems.push('a unit does not run this kind of statement');
    if (/^set\s+local\b/i.test(start)) {
      const problem = settingProblem(SET.exec(start)?.[1]);
      if (problem) problems.push(problem);
    }
    if (
      /\bCREATE\s+(GLOBAL\s+|LOCAL\s+)?TEMP(ORARY)?\s+TABLE\b/i.test(stmt) &&
      !/\bON\s+COMMIT\s+DROP\b/i.test(stmt)
    ) {
      problems.push('CREATE TEMP TABLE needs ON COMMIT DROP');
    }
  }
  for (const [re, msg] of ANYWHERE_RULES)
    if (re.test(stripped)) problems.push(msg);
  // on the whole text, comments and strings included: a setting is changed by its plain name or not at all
  if (HIDES_A_SETTING.test(text)) problems.push(HIDDEN_NAME);
  for (const m of text.matchAll(SET_CONFIG)) {
    const problem = settingProblem(m[1]) ?? (m[2] ? undefined : LASTS);
    if (problem) problems.push(problem);
  }
  return [...new Set(problems)];
}

const SQL_START =
  /^\s*(\/\*[\s\S]*?\*\/\s*)?(SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM|WITH|MERGE\s+INTO)\b/i;

export interface SourceProblem {
  line: number;
  problem: string;
}

/**
 * Find SQL string literals in TypeScript source and apply the rules: tagged, no interpolation, no banned
 * constructs. shortcut: a character scanner, not an AST, and a backtick inside `${}` ends the template early;
 * switch to the TypeScript compiler API if that ever produces a false result.
 */
export function scanSource(src: string): SourceProblem[] {
  const out: SourceProblem[] = [];
  let i = 0;
  let line = 1;
  const n = src.length;
  while (i < n) {
    const c = src[i];
    if (c === '\n') line++;
    if (c === '/' && src[i + 1] === '/') {
      while (i < n && src[i] !== '\n') i++;
      continue;
    }
    if (c === '/' && src[i + 1] === '*') {
      const end = src.indexOf('*/', i + 2);
      const stop = end < 0 ? n : end + 2;
      line += (src.slice(i, stop).match(/\n/g) ?? []).length;
      i = stop;
      continue;
    }
    if (c === "'" || c === '"' || c === '`') {
      const start = i;
      const startLine = line;
      i++;
      while (i < n && src[i] !== c) {
        if (src[i] === '\\') i++;
        if (src[i] === '\n') line++;
        i++;
      }
      const body = src.slice(start + 1, i);
      i++;
      if (SQL_START.test(body) && /\b(FROM|INTO|SET|VALUES)\b/i.test(body)) {
        if (!TAG_RE.test(body))
          out.push({
            line: startLine,
            problem: 'SQL without a /* pipeshub:module.fn */ tag',
          });
        if (c === '`' && body.includes('${'))
          out.push({
            line: startLine,
            problem: 'SQL built with interpolation; use parameters',
          });
        for (const p of lintSql(body))
          out.push({ line: startLine, problem: p });
      }
      continue;
    }
    i++;
  }
  return out;
}
