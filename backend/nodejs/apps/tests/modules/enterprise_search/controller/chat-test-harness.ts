import { EventEmitter } from 'events'
import sinon from 'sinon'
import mongoose, { Types } from 'mongoose'
import { MongoExpiredSessionError } from 'mongodb'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema'
import Citation from '../../../../src/modules/enterprise_search/schema/citation.schema'
import { OutboxEvent } from '../../../../src/libs/repositories/outbox/schema/outbox.schema'
import { Users } from '../../../../src/modules/user_management/schema/users.schema'
import { Notifications } from '../../../../src/modules/notification/schema/notification.schema'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import * as searchUtils from '../../../../src/modules/enterprise_search/utils/utils'

/**
 * Test doubles for the chat controller's outermost I/O: MongoDB (an in-memory
 * store that evaluates the controller's real query filters), the Python AI
 * service (a `fetch` stand-in that streams SSE frames on demand) and the
 * browser's SSE connection. Everything between those edges runs for real.
 */

type Doc = Record<string, unknown>
type Filter = Record<string, unknown>
type SessionDoc = InstanceType<typeof ChatSession>
type MessageDoc = InstanceType<typeof ChatSessionMessage>

const isObjectId = (value: unknown): value is Types.ObjectId =>
  value instanceof Types.ObjectId ||
  (value !== null && typeof value === 'object' && (value as { _bsontype?: unknown })._bsontype === 'ObjectId')

const normalize = (value: unknown): unknown => (isObjectId(value) ? value.toHexString() : value)

const isPlainObject = (value: unknown): value is Doc =>
  value !== null &&
  typeof value === 'object' &&
  !Array.isArray(value) &&
  !isObjectId(value) &&
  !(value instanceof Date) &&
  !(value instanceof RegExp)

/** A path part that is a number also names an array's element at that place, as the server reads `sharedWith.0`. */
const elementAt = (value: unknown[], head: string | undefined): unknown[] =>
  head !== undefined && /^\d+$/.test(head) && Number(head) < value.length ? [value[Number(head)]] : []

const valuesAt = (value: unknown, path: string[]): unknown[] => {
  if (path.length === 0) return [value]
  if (Array.isArray(value)) {
    const [head, ...rest] = path
    return [...elementAt(value, head).flatMap((item) => valuesAt(item, rest)), ...value.flatMap((item) => valuesAt(item, path))]
  }
  if (!isPlainObject(value)) return [undefined]
  const [head, ...rest] = path
  return valuesAt(value[head as string], rest)
}

/** Like `valuesAt` but leaves the last segment's array intact, which `$elemMatch` needs. */
const rawAt = (value: unknown, path: string[]): unknown[] => {
  if (path.length === 0) return [value]
  if (Array.isArray(value)) {
    const [head, ...rest] = path
    return [...elementAt(value, head).flatMap((item) => rawAt(item, rest)), ...value.flatMap((item) => rawAt(item, path))]
  }
  if (!isPlainObject(value)) return [undefined]
  const [head, ...rest] = path
  return rawAt(value[head as string], rest)
}

const deepEquals = (a: unknown, b: unknown): boolean => {
  const x = normalize(a)
  const y = normalize(b)
  if (x instanceof Date && y instanceof Date) return x.getTime() === y.getTime()
  if (Array.isArray(x) && Array.isArray(y)) return x.length === y.length && x.every((item, i) => deepEquals(item, y[i]))
  if (isPlainObject(x) && isPlainObject(y)) {
    const keys = Object.keys(x)
    return keys.length === Object.keys(y).length && keys.every((k) => k in y && deepEquals(x[k], y[k]))
  }
  return x === y
}

const equals = (candidate: unknown, expected: unknown): boolean => {
  if (Array.isArray(candidate)) return candidate.some((item) => equals(item, expected))
  const a = normalize(candidate)
  const b = normalize(expected)
  if (b === null) return a === null || a === undefined
  if (a instanceof Date && b instanceof Date) return a.getTime() === b.getTime()
  return a === b
}

/**
 * An `$in` list as one lookup: `equals` against any of its values. Exactly `values.some((a) => equals(c, a))`, without
 * a pass over the list per row.
 */
const inLookup = (values: unknown[]): ((candidate: unknown) => boolean) => {
  const same = new Set<unknown>()
  const times = new Set<number>()
  let anyNull = false
  for (const value of values) {
    const v = normalize(value)
    if (v === null) anyNull = true
    else if (v instanceof Date) times.add(v.getTime())
    // `===` never matches NaN; a Set would.
    else if (!Number.isNaN(v)) same.add(v)
  }
  const match = (candidate: unknown): boolean => {
    if (Array.isArray(candidate)) return candidate.some(match)
    const c = normalize(candidate)
    if (c === null || c === undefined) return anyNull || same.has(c)
    if (c instanceof Date) return times.has(c.getTime())
    return same.has(c)
  }
  return match
}

/**
 * The `$in` lists of the scan in progress, each turned into a lookup once: a scan of many rows against a long list
 * (MongoDB answers it from the `_id` index) stays linear. Set only while one synchronous scan runs, so a list changed
 * between two queries is never matched against an old lookup.
 */
let scanLookups: WeakMap<unknown[], (candidate: unknown) => boolean> | undefined

const scanning = <T>(scan: () => T): T => {
  if (scanLookups) return scan()
  scanLookups = new WeakMap()
  try {
    return scan()
  } finally {
    scanLookups = undefined
  }
}

const typeRank = (v: unknown): number => {
  // Aggregation sorts a missing field below null, so `$expr: {$eq: ['$absent', null]}` is false.
  if (v === undefined) return -1
  if (v === null) return 0
  if (typeof v === 'number') return 1
  if (typeof v === 'string') return 2
  if (Array.isArray(v)) return 5
  if (isObjectId(v)) return 7
  if (typeof v === 'boolean') return 8
  if (v instanceof Date) return 9
  return 4
}

/** BSON comparison order: values of different types sort by type, same-type values by value. */
const bsonOrder = (a: unknown, b: unknown): number => {
  const rankA = typeRank(a)
  const rankB = typeRank(b)
  if (rankA !== rankB) return rankA - rankB
  const x = normalize(a)
  const y = normalize(b)
  if (x instanceof Date && y instanceof Date) return x.getTime() - y.getTime()
  if (typeof x === 'number' && typeof y === 'number') return x - y
  if (typeof x === 'boolean' && typeof y === 'boolean') return Number(x) - Number(y)
  const left = typeof x === 'string' ? x : JSON.stringify(x)
  const right = typeof y === 'string' ? y : JSON.stringify(y)
  return left < right ? -1 : left > right ? 1 : 0
}

/** Query comparison brackets by BSON type: a missing field or a value of another type (a Date against an ObjectId, a string against a number) never matches. */
const compare = (candidate: unknown, bound: unknown, test: (order: number) => boolean): boolean => {
  if (Array.isArray(candidate)) return candidate.some((item) => compare(item, bound, test))
  if (candidate === undefined || candidate === null) return false
  return typeRank(candidate) === typeRank(bound) && test(bsonOrder(candidate, bound))
}

/** The `$type` names a query can state (often to match a partial index), for the values the store holds. */
const BSON_TYPES: Record<string, (value: unknown) => boolean> = {
  object: isPlainObject,
  null: (value) => value === null,
  string: (value) => typeof value === 'string',
  date: (value) => value instanceof Date,
  objectId: isObjectId,
}

/** A value's BSON type, as the server names it in its errors. */
const bsonTypeName = (value: unknown): string => {
  if (value === null) return 'null'
  if (typeof value === 'number') return Number.isInteger(value) ? 'int' : 'double'
  if (typeof value === 'boolean') return 'bool'
  return Object.entries(BSON_TYPES).find(([, is]) => is(value))?.[0] ?? typeof value
}

const LOGICAL_KEYS = new Set(['$and', '$or', '$nor', '$expr'])

const satisfiesElemMatch = (element: unknown, sub: Filter): boolean => {
  const keys = Object.keys(sub)
  const onScalars = keys.length > 0 && keys.every((k) => k.startsWith('$') && !LOGICAL_KEYS.has(k))
  if (onScalars) return !Array.isArray(element) && matchesCondition([element], sub, [element])
  return isPlainObject(element) && matchesFilter(element, sub)
}

const matchesCondition = (candidates: unknown[], condition: unknown, raw: unknown[]): boolean => {
  const isOperator = isPlainObject(condition) && Object.keys(condition).some((key) => key.startsWith('$'))
  if (!isOperator)
    return (
      candidates.some((candidate) => equals(candidate, condition)) ||
      // as the server does: an array field equals a whole array, and null matches a missing field
      raw.some((value) => Array.isArray(value) && Array.isArray(condition) && JSON.stringify(value) === JSON.stringify(condition)) ||
      (condition === null && raw.every((value) => value === undefined || value === null))
    )
  return Object.entries(condition).every(([operator, argument]) => {
    switch (operator) {
      case '$eq':
        return candidates.some((c) => equals(c, argument))
      case '$ne':
        return !candidates.some((c) => equals(c, argument))
      case '$in': {
        const values = argument as unknown[]
        if (!scanLookups) return values.some((a) => candidates.some((c) => equals(c, a)))
        let match = scanLookups.get(values)
        if (!match) {
          match = inLookup(values)
          scanLookups.set(values, match)
        }
        return candidates.some(match)
      }
      case '$not':
        return !matchesCondition(candidates, argument, raw)
      case '$nin':
        return !(argument as unknown[]).some((a) => candidates.some((c) => equals(c, a)))
      case '$exists':
        return candidates.some((c) => c !== undefined) === Boolean(argument)
      case '$gte':
        return candidates.some((c) => compare(c, argument, (o) => o >= 0))
      case '$lt':
        return candidates.some((c) => compare(c, argument, (o) => o < 0))
      case '$lte':
        return candidates.some((c) => compare(c, argument, (o) => o <= 0))
      case '$gt':
        return candidates.some((c) => compare(c, argument, (o) => o > 0))
      case '$elemMatch':
        return raw.some((r) => Array.isArray(r) && r.some((element) => satisfiesElemMatch(element, argument as Filter)))
      case '$type': {
        const isType = BSON_TYPES[argument as string]
        if (!isType) throw new Error(`The in-memory store does not understand $type ${String(argument)}`)
        return candidates.some(isType)
      }
      case '$regex': {
        const flags = typeof condition.$options === 'string' ? condition.$options : ''
        const pattern = new RegExp(String(argument), flags)
        return candidates.some((c) => typeof c === 'string' && pattern.test(c))
      }
      case '$options':
        return true
      default:
        throw new Error(`The in-memory store does not understand ${operator}; extend matchesFilter before relying on it`)
    }
  })
}

const isTruthy = (v: unknown): boolean => v !== false && v !== null && v !== undefined && v !== 0

/** The aggregation expressions `$expr` and update pipelines may use; anything else throws rather than silently matching. */
const evalExpr = (expr: unknown, doc: Doc): unknown => {
  if (typeof expr === 'string') {
    // `$$this` is the `$filter` variable, kept on the document under the key `$this`.
    return expr.startsWith('$') ? rawAt(doc, expr.slice(1).split('.'))[0] : expr
  }
  if (Array.isArray(expr)) return expr.map((item) => evalExpr(item, doc))
  if (!isPlainObject(expr)) return expr
  const keys = Object.keys(expr)
  if (keys.length !== 1 || !(keys[0] as string).startsWith('$')) return expr
  const operator = keys[0] as string
  const raw = expr[operator]
  if (operator === '$literal') return raw
  if (operator === '$filter') {
    const { input, cond } = raw as { input: unknown; cond: unknown }
    const items = evalExpr(input, doc)
    if (!Array.isArray(items)) throw new Error('$filter needs an array input')
    return items.filter((item) => isTruthy(evalExpr(cond, { ...doc, $this: item })))
  }
  const args = (Array.isArray(raw) ? raw : [raw]).map((item) => evalExpr(item, doc))
  switch (operator) {
    case '$eq':
      return bsonOrder(args[0], args[1]) === 0
    case '$ne':
      return bsonOrder(args[0], args[1]) !== 0
    case '$lt':
      return bsonOrder(args[0], args[1]) < 0
    case '$lte':
      return bsonOrder(args[0], args[1]) <= 0
    case '$gt':
      return bsonOrder(args[0], args[1]) > 0
    case '$gte':
      return bsonOrder(args[0], args[1]) >= 0
    case '$and':
      return args.every(isTruthy)
    case '$or':
      return args.some(isTruthy)
    case '$not':
      return !isTruthy(args[0])
    case '$ifNull': {
      const found = args.slice(0, -1).find((a) => a !== null && a !== undefined)
      return found ?? args[args.length - 1]
    }
    case '$size':
      if (!Array.isArray(args[0])) throw new Error('The argument to $size must be an array')
      return args[0].length
    case '$concatArrays':
      if (!args.every(Array.isArray)) throw new Error('$concatArrays only supports arrays')
      return (args as unknown[][]).flat()
    case '$replaceAll': {
      const { input, find, replacement } = raw as { input: unknown; find: unknown; replacement: unknown }
      const [text, what, by] = [input, find, replacement].map((item) => evalExpr(item, doc))
      if (text === null || text === undefined) return null
      if (typeof text !== 'string' || typeof what !== 'string' || typeof by !== 'string') throw new Error('$replaceAll only supports strings')
      return text.split(what).join(by)
    }
    case '$add':
      if (!args.every((a) => typeof a === 'number')) throw new Error('$add only supports numbers')
      return (args as number[]).reduce((sum, a) => sum + a, 0)
    default:
      throw new Error(`The in-memory store does not understand $expr.${operator.slice(1)}`)
  }
}

/** Evaluates a MongoDB query filter against one plain document, the way the server would. */
export const matchesFilter = (doc: Doc, filter: Filter): boolean =>
  Object.entries(filter).every(([key, condition]) => {
    if (key === '$or') return (condition as Filter[]).some((f) => matchesFilter(doc, f))
    if (key === '$and') return (condition as Filter[]).every((f) => matchesFilter(doc, f))
    if (key === '$nor') {
      // The server refuses an empty `$nor` outright; matching everything would hide that.
      if (!Array.isArray(condition) || condition.length === 0) throw new Error('$nor argument must be a non-empty array')
      return !(condition as Filter[]).some((f) => matchesFilter(doc, f))
    }
    if (key === '$expr') return isTruthy(evalExpr(condition, doc))
    if (key.startsWith('$')) throw new Error(`The in-memory store does not understand ${key}`)
    const path = key.split('.')
    return matchesCondition(valuesAt(doc, path), condition, rawAt(doc, path))
  })

interface QueryState {
  sort?: Record<string, 1 | -1>
  skip?: number
  limit?: number
  lean: boolean
  populate?: boolean
  session?: unknown
  exclude?: string[]
  /** The top-level fields a projection names; absent, every field. */
  include?: string[]
}

/** Chainable, awaitable stand-in for a Mongoose query. */
export class FakeQuery<T> implements PromiseLike<T> {
  private readonly state: QueryState = { lean: false }

  constructor(private readonly run: (state: QueryState) => T) {}

  sort(sort: Record<string, 1 | -1>): this {
    this.state.sort = sort
    return this
  }
  skip(skip: number): this {
    this.state.skip = skip
    return this
  }
  limit(limit: number): this {
    this.state.limit = limit
    return this
  }
  lean(): this {
    this.state.lean = true
    return this
  }
  /**
   * Honours a projection on `lean()` results as Mongoose does: `-field` (or `field: 0`) drops the field; named fields
   * (`field` or `field: 1`) keep only those (a nested path, its top-level field), `_id` unless it is dropped, and any
   * `+field` beside them. A `+field` alone adds a hidden field to the whole row, which every row here already holds. A
   * dropped nested path keeps its top-level field: rows here are never read that way.
   */
  select(projection?: unknown): this {
    if (projection !== null && typeof projection === 'object' && !Array.isArray(projection)) {
      const entries = Object.entries(projection as Doc)
      const off = (value: unknown): boolean => value === 0 || value === false
      const excluded = entries.filter(([field, value]) => off(value) && !field.includes('.')).map(([field]) => field)
      const named = entries.filter(([, value]) => !off(value)).map(([field]) => field.split('.')[0] as string)
      this.state.exclude = [...(this.state.exclude ?? []), ...excluded]
      if (named.length > 0) this.state.include = [...(this.state.include ?? []), ...named]
    } else if (typeof projection === 'string') {
      const tokens = projection.split(/\s+/).filter((token) => token !== '')
      const top = (token: string): string => token.split('.')[0] as string
      const excluded = tokens.filter((token) => token.startsWith('-')).map((token) => token.slice(1))
      const named = tokens.filter((token) => !token.startsWith('-') && !token.startsWith('+')).map(top)
      const added = tokens.filter((token) => token.startsWith('+')).map((token) => top(token.slice(1)))
      this.state.exclude = [...(this.state.exclude ?? []), ...excluded]
      if (named.length > 0) this.state.include = [...(this.state.include ?? []), ...named, ...added]
    }
    return this
  }
  populate(): this {
    this.state.populate = true
    return this
  }
  read(): this {
    return this
  }
  session(session: unknown): this {
    assertSessionUsable({ session })
    this.state.session = session
    return this
  }
  /** The rows one by one, as Mongoose's query cursor gives them. */
  async *cursor(): AsyncGenerator {
    yield* (await this.exec()) as unknown as unknown[]
  }
  exec(): Promise<T> {
    return Promise.resolve().then(() => this.run(this.state))
  }
  then<R1 = T, R2 = never>(
    onFulfilled?: ((value: T) => R1 | PromiseLike<R1>) | null,
    onRejected?: ((reason: unknown) => R2 | PromiseLike<R2>) | null,
  ): Promise<R1 | R2> {
    return this.exec().then(onFulfilled, onRejected)
  }
}

export interface StoredDoc {
  toObject(): unknown
  $session(session?: unknown): unknown
}

/** Mongoose ties a query's session to every document it returns (`lib/query.js`), so a later bare `save()` reuses it. */
const bindSession = <D extends StoredDoc>(doc: D, state: QueryState): D => {
  if (state.session != null) doc.$session(state.session)
  return doc
}

/** Mongoose hydrates a new document for every read: what a caller changes on one reaches the store only by a write. */
const copyOf = <D extends StoredDoc>(doc: D): D =>
  (doc.constructor as unknown as { hydrate(o: unknown): D }).hydrate(doc.toObject())

export const shape = (docs: StoredDoc[], state: QueryState, copies = false): unknown[] => {
  let rows = [...docs]
  const sortEntries = Object.entries(state.sort ?? {})
  if (sortEntries.length > 0) {
    rows.sort((x, y) => {
      for (const [field, direction] of sortEntries) {
        const a = normalize((x as unknown as Doc)[field]) as number | string
        const b = normalize((y as unknown as Doc)[field]) as number | string
        // MongoDB orders a missing or null field before every value. Without this a
        // missing field compares as equal to everything, hiding sort-order bugs.
        const aMissing = a === undefined || a === null
        const bMissing = b === undefined || b === null
        if (aMissing || bMissing) {
          if (aMissing && !bMissing) return -direction
          if (!aMissing && bMissing) return direction
          continue
        }
        if (a < b) return -direction
        if (a > b) return direction
      }
      return 0
    })
  }
  if (state.skip) rows = rows.slice(state.skip)
  if (state.limit) rows = rows.slice(0, state.limit)
  if (!state.lean) return rows.map((row) => bindSession(copies ? copyOf(row) : row, state))
  return rows.map((row) => {
    const object = row.toObject() as Doc
    for (const field of state.exclude ?? []) delete object[field]
    if (state.include) {
      const kept = new Set([...((state.exclude ?? []).includes('_id') ? [] : ['_id']), ...state.include])
      for (const field of Object.keys(object)) if (!kept.has(field)) delete object[field]
    }
    return object
  })
}

type SessionOption = { session?: unknown } | null | undefined
type UpdateOptions = {
  session?: unknown
  arrayFilters?: Filter[]
  new?: boolean
  returnDocument?: 'before' | 'after'
  upsert?: boolean
} | null | undefined

interface UpdateResult {
  acknowledged: boolean
  matchedCount: number
  modifiedCount: number
}

/**
 * Stored metadata in the two forms a repository meets: a real `lean()` row and an aggregate give an object, a
 * document's `toObject()` a Map. This store's lean rows are `toObject()`, so a test that needs the object asks for it.
 */
export const METADATA_FORMS = ['object', 'map'] as const
export const holdMetadataAs = (doc: SessionDoc, form: (typeof METADATA_FORMS)[number]): void => {
  if (form === 'map') return
  const read = doc.toObject.bind(doc) as (options?: object) => Doc
  Object.assign(doc, { toObject: (options?: object) => read({ ...options, flattenMaps: true }) })
}
/** The answer as text, with what a Map holds written out: JSON alone writes `{}` and would hide it. */
export const textOf = (body: unknown): string =>
  JSON.stringify(body, (_key, value: unknown) => (value instanceof Map ? Object.fromEntries(value) : value))

export const plain = (doc: { toObject(): unknown }): Doc => doc.toObject() as Doc

const assertNoUpsert = (options: UpdateOptions): void => {
  if (options?.upsert) throw new Error('The in-memory store does not understand upsert; extend the update stubs before relying on it')
}

/** Mirrors the MongoDB driver and Mongoose, which refuse any operation on an ended session. */
const assertSessionUsable = (options: SessionOption): void => {
  const session = options?.session as { hasEnded?: boolean } | undefined
  if (session?.hasEnded === true) {
    throw new MongoExpiredSessionError('Use of expired sessions is not permitted')
  }
}

const pathValue = (doc: unknown, path: string): unknown =>
  path === ''
    ? doc
    : path.split('.').reduce<unknown>((value, token) => {
        if (Array.isArray(value)) return value[Number(token)]
        return isPlainObject(value) ? value[token] : undefined
      }, doc)

const arrayFilterIdentifier = (filter: Filter): string | undefined => {
  const [key, condition] = Object.entries(filter)[0] ?? []
  if (key === undefined) return undefined
  if (key.startsWith('$')) return arrayFilterIdentifier((condition as Filter[])[0] ?? {})
  return key.split('.')[0]
}

/** Every top-level field name an array filter names, through `$or`, `$and` and `$nor` too. */
const arrayFilterNames = (filter: Filter): string[] =>
  Object.entries(filter).flatMap(([key, condition]) =>
    key.startsWith('$') ? (Array.isArray(condition) ? condition.flatMap((f) => arrayFilterNames(f as Filter)) : []) : [key.split('.')[0] as string],
  )

/** The `$[identifier]`s of an update, each with the first path that uses it. */
const filteredIdentifiers = (update: Doc | Doc[]): Map<string, string> => {
  const used = new Map<string, string>()
  if (Array.isArray(update)) return used
  for (const [key, value] of Object.entries(update)) {
    for (const path of key.startsWith('$') ? Object.keys(isPlainObject(value) ? value : {}) : [key]) {
      for (const match of path.matchAll(/\$\[([^\]]+)\]/g)) if (!used.has(match[1] as string)) used.set(match[1] as string, path)
    }
  }
  return used
}

/**
 * The server checks `arrayFilters` when it parses the update, before it reads a document, so a bad one fails even when
 * nothing matches: one top-level field name per filter, alphanumeric from a lowercase letter, one filter per
 * identifier, each filter used by the update, and each identifier the update uses filtered.
 */
const assertArrayFilters = (update: Doc | Doc[], arrayFilters: Filter[] | undefined): void => {
  const used = filteredIdentifiers(update)
  const named = new Set<string>()
  for (const filter of arrayFilters ?? []) {
    const names = [...new Set(arrayFilterNames(filter))]
    if (names.length === 0) throw new Error('Cannot use an expression without a top-level field name in arrayFilters')
    if (names.length > 1) {
      throw new Error(`Error parsing array filter :: caused by :: Expected a single top-level field name, found ${names.map((n) => `'${n}'`).join(' and ')}`)
    }
    const name = names[0] as string
    if (!/^[a-z][a-zA-Z0-9]*$/.test(name)) {
      throw new Error(`Error parsing array filter :: caused by :: The top-level field name must be an alphanumeric string beginning with a lowercase letter, found '${name}'`)
    }
    if (named.has(name)) throw new Error(`Found multiple array filters with the same top-level field name ${name}`)
    named.add(name)
    if (!used.has(name)) throw new Error(`The array filter for identifier '${name}' was not used in the update`)
  }
  for (const [identifier, path] of used) {
    if (!named.has(identifier)) throw new Error(`No array filter found for identifier '${identifier}' in path '${path}'`)
  }
}

/** The index the plain positional `$` stands for: the first element the query's predicate on that array matched. */
const positionalIndex = (doc: Doc, filter: Filter | undefined, arrayPath: string): number => {
  const items = pathValue(doc, arrayPath)
  if (Array.isArray(items) && filter) {
    for (const [key, condition] of Object.entries(filter)) {
      let test: ((item: unknown) => boolean) | undefined
      if (key === arrayPath) {
        const sub = isPlainObject(condition) ? condition.$elemMatch : undefined
        test = (item) => (sub ? satisfiesElemMatch(item, sub as Filter) : matchesCondition([item], condition, [item]))
      } else if (key.startsWith(`${arrayPath}.`)) {
        const rest = key.slice(arrayPath.length + 1)
        test = (item) => isPlainObject(item) && matchesFilter(item, { [rest]: condition })
      }
      const index = test ? items.findIndex(test) : -1
      if (index >= 0) return index
    }
  }
  throw new Error('The positional operator did not find the match needed from the query')
}

interface UpdateContext {
  filter?: Filter
  arrayFilters?: Filter[]
  isInsert?: boolean
}

/** Replaces `$`, `$[]` and `$[ident]` segments with the concrete array indexes they stand for. */
const expandPath = (doc: Doc, path: string, ctx: UpdateContext): string[] => {
  let prefixes: string[][] = [[]]
  for (const token of path.split('.')) {
    if (token !== '$' && !token.startsWith('$[')) {
      prefixes = prefixes.map((prefix) => [...prefix, token])
      continue
    }
    prefixes = prefixes.flatMap((prefix) => {
      const arrayPath = prefix.join('.')
      const items = pathValue(doc, arrayPath)
      if (!Array.isArray(items)) {
        throw new Error(`The path '${arrayPath}' must exist in the document in order to apply array updates`)
      }
      let indexes: number[]
      if (token === '$') {
        indexes = [positionalIndex(doc, ctx.filter, arrayPath)]
      } else if (token === '$[]') {
        indexes = items.map((_, i) => i)
      } else {
        const identifier = token.slice(2, -1)
        const filters = (ctx.arrayFilters ?? []).filter((f) => arrayFilterIdentifier(f) === identifier)
        if (filters.length === 0) throw new Error(`No array filter found for identifier '${identifier}' in path '${path}'`)
        indexes = items.flatMap((item, i) => (filters.every((f) => matchesFilter({ [identifier]: item }, f)) ? [i] : []))
      }
      return indexes.map((i) => [...prefix, String(i)])
    })
  }
  return prefixes.map((prefix) => prefix.join('.'))
}

const UPDATE_OPERATORS = new Set(['$set', '$unset', '$inc', '$push', '$pull', '$addToSet', '$setOnInsert', '$max', '$min'])

const matchesPullCondition = (element: unknown, condition: unknown): boolean => {
  if (!isPlainObject(condition)) return equals(element, condition)
  if (Object.keys(condition).some((k) => k.startsWith('$'))) return matchesCondition([element], condition, [element])
  return isPlainObject(element) && matchesFilter(element, condition)
}

const applyUpdate = (doc: SessionDoc | MessageDoc, update: Doc | Doc[], ctx: UpdateContext = {}): void => {
  // An update pipeline: each `$set` stage is evaluated against the document as the stage before left it.
  if (Array.isArray(update)) {
    for (const stage of update) {
      if (Object.keys(stage).some((key) => key !== '$set')) {
        throw new Error('The in-memory store only understands $set stages in an update pipeline')
      }
      for (const [path, expr] of Object.entries(stage.$set as Doc)) doc.set(path, evalExpr(expr, plain(doc)))
    }
    return
  }
  for (const key of Object.keys(update)) {
    if (key.startsWith('$') && !UPDATE_OPERATORS.has(key)) {
      throw new Error(`The in-memory store does not understand ${key}; extend applyUpdate before relying on it`)
    }
  }
  const operators = Object.keys(update).some((key) => key.startsWith('$'))
  const each = (source: Doc | undefined, apply: (path: string, value: unknown) => void): void => {
    for (const [path, value] of Object.entries(source ?? {})) {
      for (const concrete of expandPath(plain(doc), path, ctx)) apply(concrete, value)
    }
  }
  const currentArray = (path: string): unknown[] => {
    const value = pathValue(plain(doc), path)
    return Array.isArray(value) ? value : []
  }
  const set = (path: string, value: unknown): void => {
    doc.set(path, value)
  }

  // Mongoose folds top-level non-operator keys into `$set` even next to operators such as `$inc`.
  const flat = Object.fromEntries(Object.entries(update).filter(([key]) => !key.startsWith('$')))
  each(operators ? { ...flat, ...(update.$set as Doc | undefined) } : update, set)
  if (ctx.isInsert) each(update.$setOnInsert as Doc | undefined, set)
  each(update.$unset as Doc | undefined, (path) => doc.set(path, undefined))
  each(update.$inc as Doc | undefined, (path, value) => doc.set(path, Number(doc.get(path) ?? 0) + Number(value)))
  each(update.$push as Doc | undefined, (path, value) => {
    const current = pathValue(plain(doc), path)
    if (current !== undefined && !Array.isArray(current)) {
      throw new Error(`The field '${path}' must be an array but is of type ${bsonTypeName(current)} in document {_id: ${String(doc.get('_id'))}}`)
    }
    const modifiers = isPlainObject(value) && Array.isArray(value.$each) ? value : undefined
    for (const modifier of Object.keys(modifiers ?? {})) {
      if (modifier !== '$each' && modifier !== '$slice') {
        throw new Error(`The in-memory store does not understand ${modifier} in $push; extend applyUpdate before relying on it`)
      }
    }
    const next = [...currentArray(path), ...(modifiers ? (modifiers.$each as unknown[]) : [value])]
    const slice = modifiers?.$slice
    doc.set(path, typeof slice === 'number' ? (slice < 0 ? next.slice(slice) : next.slice(0, slice)) : next)
  })
  each(update.$pull as Doc | undefined, (path, condition) =>
    doc.set(path, currentArray(path).filter((element) => !matchesPullCondition(element, condition))),
  )
  each(update.$addToSet as Doc | undefined, (path, value) => {
    const additions = isPlainObject(value) && Array.isArray(value.$each) ? value.$each : [value]
    const next = currentArray(path)
    for (const addition of additions) if (!next.some((existing) => deepEquals(existing, addition))) next.push(addition)
    doc.set(path, next)
  })
  each(update.$max as Doc | undefined, (path, value) => {
    const current = pathValue(plain(doc), path)
    if (current === undefined || current === null || bsonOrder(value, current) > 0) doc.set(path, value)
  })
  each(update.$min as Doc | undefined, (path, value) => {
    const current = pathValue(plain(doc), path)
    if (current === undefined || current === null || bsonOrder(value, current) < 0) doc.set(path, value)
  })
}

export interface StoreOptions {
  /**
   * Every read hands back a new document and a save stores what it wrote, as MongoDB does: a caller's unsaved change to
   * what it read never reaches the store. Off, a read hands back the stored row itself, which a double that writes by
   * changing what it read relies on.
   */
  copies?: boolean
}

/** Every chat session and message the controller reads or writes, held in memory. */
export class InMemoryChatStore {
  constructor(private readonly options: StoreOptions = {}) {}

  readonly sessions: SessionDoc[] = []
  readonly messages: MessageDoc[] = []
  /** Every citation the controller saved, so `populate` can resolve message citations. */
  readonly citations: Array<InstanceType<typeof Citation>> = []
  /** One entry per write the controller performed, so a test can prove nothing was written. */
  readonly writes: string[] = []
  /** The change rows conversation writes appended to the outbox, as their envelopes' payloads. */
  readonly changeRows: Array<Record<string, unknown>> = []
  /** Every inbox notification the controller created. */
  readonly notifications: Doc[] = []

  /**
   * Sharing writes an inbox notification and looks up the sharer's name. Call this in a test that
   * shares a chat, so neither reaches a database; each notification lands in `notifications`.
   */
  stubNotifications(): void {
    const store = this
    sinon.stub(Users, 'findOne').callsFake((() => new FakeQuery(() => ({ fullName: 'Owner Person' }))) as never)
    sinon.stub(Notifications, 'create').callsFake((async (doc: Doc) => {
      store.notifications.push(doc)
      return { toObject: () => doc }
    }) as never)
  }
  /** Further model stubs `install()` applies, for collections other suites add. */
  static readonly installers: Array<(store: InMemoryChatStore) => void> = []

  addSession(fields: Doc): SessionDoc {
    const doc = new ChatSession({ lastActivityAt: Date.now(), status: 'Complete', ...fields })
    this.sessions.push(doc)
    return doc
  }

  addMessage(session: SessionDoc, fields: Doc): MessageDoc {
    const seq = ((session.get('nextSeq') as number | undefined) ?? 0) + 1
    session.set('nextSeq', seq)
    // A stored row always has `createdAt` (schema timestamps); feedback reads it.
    const doc = new ChatSessionMessage({ sessionId: session._id, orgId: session.orgId, seq, createdAt: new Date(), ...fields })
    this.messages.push(doc)
    return doc
  }

  addCitation(fields: Doc): InstanceType<typeof Citation> {
    const doc = new Citation(fields)
    this.citations.push(doc)
    return doc
  }

  /** The unique indexes of `chatSessionMessages`: `{sessionId, seq}` and the partial `{sessionId, authorUserId, clientMessageId}`. */
  assertUniqueKeys(doc: MessageDoc): void {
    const key = (m: MessageDoc, fields: string[]): string => JSON.stringify(fields.map((f) => normalize(m.get(f))))
    // An edition's field: read by path, as the schema here may not declare it.
    const clientKey = typeof doc.get('clientMessageId') === 'string' ? ['sessionId', 'authorUserId', 'clientMessageId'] : undefined
    for (const other of this.messages) {
      if (key(other, ['sessionId', 'seq']) === key(doc, ['sessionId', 'seq'])) {
        throw Object.assign(new Error('E11000 duplicate key error collection: chatSessionMessages index: sessionId_1_seq_1'), { code: 11000, keyPattern: { sessionId: 1, seq: 1 } })
      }
      if (clientKey && typeof other.get('clientMessageId') === 'string' && key(other, clientKey) === key(doc, clientKey)) {
        throw Object.assign(new Error('E11000 duplicate key error collection: chatSessionMessages index: sessionId_1_authorUserId_1_clientMessageId_1'), {
          code: 11000,
          keyPattern: { sessionId: 1, authorUserId: 1, clientMessageId: 1 },
        })
      }
    }
  }

  /** The partial unique index `{orgId, initiator, creationKey}` of `chatSessions`. */
  assertUniqueCreationKey(doc: SessionDoc): void {
    const key = doc.get('creationKey') as unknown
    if (typeof key !== 'string') return
    const same = (other: SessionDoc): boolean =>
      other.get('creationKey') === key &&
      String(other.get('orgId')) === String(doc.get('orgId')) &&
      String(other.get('initiator')) === String(doc.get('initiator'))
    if (this.sessions.some(same)) {
      throw Object.assign(new Error('E11000 duplicate key error collection: chatSessions index: orgId_1_initiator_1_creationKey_1'), {
        code: 11000,
        keyPattern: { orgId: 1, initiator: 1, creationKey: 1 },
      })
    }
  }

  session(id: unknown): SessionDoc | undefined {
    return this.sessions.find((s) => String(s._id) === String(id))
  }

  messagesOf(sessionId: unknown): Doc[] {
    return this.messages
      .filter((m) => String(m.sessionId) === String(sessionId))
      .sort((a, b) => a.seq - b.seq)
      .map(plain)
  }

  private findSessions(filter: Filter): SessionDoc[] {
    return scanning(() => this.sessions.filter((s) => matchesFilter(plain(s), filter)))
  }

  /** What `populate('citations.citationId')` does to a lean message row. */
  populated(rows: unknown[], state: QueryState): unknown[] {
    if (!state.populate || !state.lean) return rows
    return rows.map((row) => {
      const message = row as Doc
      if (!Array.isArray(message.citations)) return row
      return {
        ...message,
        citations: (message.citations as Doc[]).map((c) => {
          const doc = this.citations.find((x) => String(x._id) === String(c.citationId))
          return doc ? { ...c, citationId: doc.toObject() } : c
        }),
      }
    })
  }

  private findMessages(filter: Filter): MessageDoc[] {
    return scanning(() => this.messages.filter((m) => matchesFilter(plain(m), filter)))
  }

  install(): void {
    // eslint-disable-next-line @typescript-eslint/no-this-alias
    const store = this
    const copies = this.options.copies === true
    const handed = <D extends StoredDoc>(doc: D): D => (copies ? copyOf(doc) : doc)
    const one = (doc: StoredDoc | undefined, state: QueryState): unknown =>
      doc === undefined ? null : state.lean ? doc.toObject() : bindSession(handed(doc), state)
    const withSession = <T>(query: FakeQuery<T>, options: SessionOption): FakeQuery<T> =>
      options?.session != null ? query.session(options.session) : query

    // Real Mongoose `save()` runs, so its session rules apply: `save({ session })` ties the
    // session to the document and a later bare `save()` reuses it. Only the collection
    // write, the driver call, is faked, and it refuses an ended session as the driver does.
    const acknowledge = (options: SessionOption): Promise<Record<string, unknown>> => {
      assertSessionUsable(options)
      return Promise.resolve({ acknowledged: true, matchedCount: 1, modifiedCount: 1 })
    }
    // Every conversation write appends its change row to the outbox (`change-rows/mongo.ts`); this store keeps it too.
    sinon.stub(OutboxEvent, 'insertMany').callsFake(((docs: Array<{ value: string }>, options?: SessionOption) => {
      assertSessionUsable(options)
      for (const doc of docs) store.changeRows.push((JSON.parse(doc.value) as { payload: Record<string, unknown> }).payload)
      return Promise.resolve(docs)
    }) as never)
    for (const collection of [ChatSession.collection, Citation.collection]) {
      sinon.stub(collection, 'insertOne').callsFake(((_doc: unknown, options?: SessionOption) => acknowledge(options)) as never)
    }
    sinon.stub(Citation.collection, 'updateOne').callsFake(((_filter: unknown, _update: unknown, options?: SessionOption) =>
      acknowledge(options)) as never)
    // A stored row saving itself already holds its change; applying the save's update again would repeat a `$push`.
    const selfSaves = new Set<SessionDoc>()
    // `save()` on a document read from the store sends only its changes, as it does to the server.
    sinon.stub(ChatSession.collection, 'updateOne').callsFake(((filter: Filter, update: Doc, options?: SessionOption) => {
      assertSessionUsable(options)
      const doc = store.findSessions(filter)[0]
      if (doc && !selfSaves.has(doc)) applyUpdate(doc, update, { filter })
      const matched = doc ? 1 : 0
      return Promise.resolve({ acknowledged: true, matchedCount: matched, modifiedCount: matched })
    }) as never)
    const realSessionSave = ChatSession.prototype.save
    sinon.stub(ChatSession.prototype, 'save').callsFake(async function (this: SessionDoc, options?: SessionOption) {
      store.writes.push('chatSession.save')
      // Checked and tracked before the first await, so two creates racing on one key cannot both pass.
      const tracked = store.sessions.includes(this)
      const inserting = !tracked && this.isNew
      if (inserting) {
        store.assertUniqueCreationKey(this)
        store.sessions.push(this)
      }
      if (tracked) selfSaves.add(this)
      try {
        const saved = await realSessionSave.call(this, options as never)
        // The store keeps what was written, not the caller's document.
        const at = inserting && copies ? store.sessions.indexOf(this) : -1
        if (at >= 0) store.sessions[at] = copyOf(this)
        return saved
      } catch (error) {
        if (inserting) store.sessions.splice(store.sessions.indexOf(this), 1)
        throw error
      } finally {
        selfSaves.delete(this)
      }
    } as never)
    sinon.stub(ChatSession, 'deleteOne').callsFake(((filter: Filter) => {
      const doomed = store.findSessions(filter)[0]
      if (doomed) store.sessions.splice(store.sessions.indexOf(doomed), 1)
      store.writes.push('chatSession.deleteOne')
      return new FakeQuery(() => ({ acknowledged: true, deletedCount: doomed ? 1 : 0 }))
    }) as never)
    sinon.stub(ChatSession, 'findOne').callsFake(((filter: Filter, _projection?: unknown, options?: SessionOption) => {
      assertSessionUsable(options)
      return withSession(new FakeQuery((state) => one(store.findSessions(filter)[0], state)), options)
    }) as never)
    sinon.stub(ChatSession, 'findById').callsFake(((id: unknown) =>
      new FakeQuery((state) => one(store.session(id), state))) as never)
    sinon.stub(ChatSession, 'find').callsFake(((filter: Filter) =>
      Object.assign(new FakeQuery((state) => shape(store.findSessions(filter), state, copies)), { cast: () => filter })) as never)
    sinon.stub(ChatSession, 'countDocuments').callsFake(((filter: Filter) =>
      new FakeQuery(() => store.findSessions(filter).length)) as never)
    const asUpdated = (doc: SessionDoc | MessageDoc | undefined, filter: Filter, update: Doc, options: UpdateOptions): FakeQuery<unknown> => {
      assertSessionUsable(options)
      assertNoUpsert(options)
      assertArrayFilters(update, options?.arrayFilters)
      // Mongoose returns the pre-update document unless the caller asks for `new: true` or `returnDocument: 'after'`.
      const returnsBefore = !(options?.new === true || options?.returnDocument === 'after')
      const before = doc ? plain(doc) : undefined
      if (doc) applyUpdate(doc, update, { filter, arrayFilters: options?.arrayFilters })
      // The server answers with the document as this update left it, even if another update lands before the caller reads it.
      const after = doc && !returnsBefore ? (doc.constructor as unknown as { hydrate(o: unknown): StoredDoc }).hydrate(plain(doc)) : undefined
      return new FakeQuery((state) => {
        if (after) return state.lean ? after.toObject() : bindSession(after, state)
        if (!doc || !before || !returnsBefore) return one(doc, state)
        if (state.lean) return before
        return bindSession((doc.constructor as unknown as { hydrate(o: unknown): MessageDoc }).hydrate(before), state)
      })
    }
    // Only a matched filter writes, so a lost race or a failed fence leaves `writes` untouched.
    // `stamp`: every matched write also moves `updatedAt`, as Mongoose's timestamps middleware does for a schema with
    // `timestamps: true` (as `save()` does), unless the update sets it. `modifiedCount` counts the caller's own operators.
    const updateStub =
      <D extends SessionDoc | MessageDoc>(find: (filter: Filter) => D[], label: string, many: boolean, stamp = false) =>
      (filter: Filter, update: Doc, options?: UpdateOptions) => {
        assertSessionUsable(options)
        assertNoUpsert(options)
        return withSession(
          new FakeQuery<UpdateResult>(() => {
            assertArrayFilters(update, options?.arrayFilters)
            const matched = many ? find(filter) : find(filter).slice(0, 1)
            let modifiedCount = 0
            const setsUpdatedAt = 'updatedAt' in ((update.$set as Doc | undefined) ?? {})
            for (const doc of matched) {
              const before = JSON.stringify(plain(doc))
              applyUpdate(doc, update, { filter, arrayFilters: options?.arrayFilters })
              if (JSON.stringify(plain(doc)) !== before) modifiedCount += 1
              if (stamp && !setsUpdatedAt) applyUpdate(doc, { $set: { updatedAt: new Date() } }, { filter })
            }
            if (matched.length > 0) store.writes.push(label)
            return { acknowledged: true, matchedCount: matched.length, modifiedCount }
          }),
          options,
        )
      }
    sinon.stub(ChatSession, 'updateOne').callsFake(updateStub((f) => store.findSessions(f), 'chatSession.updateOne', false, true) as never)
    sinon.stub(ChatSession, 'updateMany').callsFake(updateStub((f) => store.findSessions(f), 'chatSession.updateMany', true, true) as never)
    sinon.stub(ChatSessionMessage, 'updateOne').callsFake(updateStub((f) => store.findMessages(f), 'message.updateOne', false) as never)
    sinon.stub(ChatSessionMessage, 'updateMany').callsFake(updateStub((f) => store.findMessages(f), 'message.updateMany', true) as never)
    sinon.stub(ChatSession, 'findOneAndUpdate').callsFake(((filter: Filter, update: Doc, options?: UpdateOptions) => {
      const doc = store.findSessions(filter)[0]
      const query = asUpdated(doc, filter, update, options)
      if (doc) store.writes.push((update.$inc as Doc | undefined)?.nextSeq !== undefined ? 'chatSession.allocateSeq' : 'chatSession.update')
      return query
    }) as never)

    sinon.stub(ChatSessionMessage, 'insertMany').callsFake(((docs: Doc[], options?: SessionOption) => {
      assertSessionUsable(options)
      const inserted = docs.map((fields) => new ChatSessionMessage(fields))
      for (const doc of inserted) store.assertUniqueKeys(doc)
      store.messages.push(...inserted.map(handed))
      store.writes.push('message.insert')
      return Promise.resolve(inserted)
    }) as never)
    // The projection is honoured, as MongoDB does: a read that leaves a field out must not see it here either.
    sinon.stub(ChatSessionMessage, 'find').callsFake(((filter: Filter, projection?: unknown, options?: SessionOption) => {
      assertSessionUsable(options)
      return withSession(
        new FakeQuery((state) => store.populated(shape(store.findMessages(filter), state, copies), state)).select(projection),
        options,
      )
    }) as never)
    sinon.stub(ChatSessionMessage, 'countDocuments').callsFake(((filter: Filter) =>
      new FakeQuery(() => store.findMessages(filter).length)) as never)
    sinon.stub(ChatSessionMessage, 'findOne').callsFake(((filter: Filter, projection?: unknown, options?: SessionOption) => {
      assertSessionUsable(options)
      // `findOne(...).sort(...)` returns the first row in that order, as MongoDB does.
      return withSession(
        new FakeQuery((state) => shape(store.findMessages(filter), { ...state, limit: 1 }, copies)[0] ?? null).select(projection),
        options,
      )
    }) as never)
    sinon.stub(ChatSessionMessage, 'findOneAndReplace').callsFake(((filter: Filter, replacement: Doc, options?: SessionOption) => {
      assertSessionUsable(options)
      const index = store.messages.findIndex((m) => matchesFilter(plain(m), filter))
      if (index < 0) return new FakeQuery(() => null)
      const existing = store.messages[index] as MessageDoc
      const replaced = new ChatSessionMessage({ ...replacement, _id: existing._id })
      store.messages[index] = replaced
      store.writes.push('message.replace')
      return new FakeQuery((state) => one(replaced, state))
    }) as never)
    sinon.stub(ChatSessionMessage, 'deleteMany').callsFake(((filter: Filter) => {
      const doomed = new Set(store.findMessages(filter))
      store.messages.splice(0, store.messages.length, ...store.messages.filter((m) => !doomed.has(m)))
      if (doomed.size > 0) store.writes.push('message.delete')
      return new FakeQuery(() => ({ acknowledged: true, deletedCount: doomed.size }))
    }) as never)
    sinon.stub(ChatSessionMessage, 'findOneAndUpdate').callsFake(((filter: Filter, update: Doc, options?: UpdateOptions) => {
      const doc = store.findMessages(filter)[0]
      const query = asUpdated(doc, filter, update, options)
      if (doc) store.writes.push('message.update')
      return query
    }) as never)

    const realCitationSave = Citation.prototype.save
    sinon.stub(Citation.prototype, 'save').callsFake(function (this: InstanceType<typeof Citation>, options?: SessionOption) {
      store.writes.push('citation.save')
      // A later populated read finds it, as it would in the database.
      store.citations.push(this)
      return realCitationSave.call(this, options as never)
    } as never)
    // Real Mongoose `insertMany()` runs, as `save()` does: it validates the documents and stamps them (timestamps, the
    // version key) itself. Only the driver call is faked; what it inserted a later populated read finds, as after a save.
    const realCitationInsertMany = Citation.insertMany.bind(Citation)
    sinon.stub(Citation.collection, 'insertMany').callsFake(((docs: Array<{ _id?: unknown }>, options?: SessionOption) => {
      assertSessionUsable(options)
      return Promise.resolve({
        acknowledged: true,
        insertedCount: docs.length,
        insertedIds: Object.fromEntries(docs.map((doc, index) => [index, doc._id])),
      })
    }) as never)
    sinon.stub(Citation, 'insertMany').callsFake((async (docs: unknown[], options?: Record<string, unknown>) => {
      store.writes.push(...docs.map(() => 'citation.save'))
      const inserted = (await realCitationInsertMany(docs as never, options as never)) as unknown as Array<InstanceType<typeof Citation>>
      store.citations.push(...inserted)
      return inserted
    }) as never)
    sinon.stub(Citation, 'updateMany').callsFake((() => {
      store.writes.push('citation.updateMany')
      return new FakeQuery(() => ({ modifiedCount: 0 }))
    }) as never)
    sinon.stub(Users, 'find').callsFake((() => new FakeQuery(() => [])) as never)
    sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
    sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
    for (const installer of InMemoryChatStore.installers) installer(store)
  }
}

/**
 * A replica-set session that behaves like the driver's: usable inside and
 * after `withTransaction`, refused by every operation once `endSession()` ran.
 * A class instance, like the driver's, so Mongoose keeps it rather than cloning it.
 */
export class FakeReplicaSetSession {
  hasEnded = false
  withTransaction<T>(fn: () => Promise<T>): Promise<T> {
    return fn()
  }
  startTransaction(): void {}
  commitTransaction(): Promise<void> {
    return Promise.resolve()
  }
  abortTransaction(): Promise<void> {
    return Promise.resolve()
  }
  inTransaction(): boolean {
    return false
  }
  endSession(): Promise<void> {
    this.hasEnded = true
    return Promise.resolve()
  }
}

export const fakeReplicaSetSession = (): FakeReplicaSetSession => new FakeReplicaSetSession()

export interface SSEEvent {
  event: string
  data: Record<string, unknown>
}

/** The browser end of an SSE connection (and of a plain JSON reply). */
export class FakeSSEResponse extends EventEmitter {
  statusCode: number | undefined
  headersSent = false
  writableEnded = false
  writableFinished = false
  /** Set once the browser's socket is gone: Node then drops writes instead of throwing. */
  destroyed = false
  body = ''
  jsonBody: unknown
  writesAfterEnd = 0
  readonly headers: Record<string, string> = {}
  private resolveEnded: () => void = () => undefined
  readonly ended: Promise<void> = new Promise((resolve) => {
    this.resolveEnded = resolve
  })

  writeHead(statusCode: number, headers: Record<string, string> = {}): this {
    this.statusCode = statusCode
    this.headersSent = true
    for (const [name, value] of Object.entries(headers)) this.headers[name.toLowerCase()] = value
    return this
  }
  setHeader(name: string, value: string): this {
    this.headers[name.toLowerCase()] = value
    return this
  }
  status(statusCode: number): this {
    this.statusCode = statusCode
    return this
  }
  json(body: unknown): this {
    this.jsonBody = body
    this.end()
    return this
  }
  write(chunk: string): boolean {
    if (this.writableEnded) this.writesAfterEnd += 1
    else if (!this.destroyed) this.body += chunk
    return true
  }
  end(): this {
    if (!this.writableEnded) {
      this.writableEnded = true
      this.writableFinished = true
      this.resolveEnded()
      this.emit('close')
    }
    return this
  }
  flush(): void {}

  /** The user closed the tab or hit stop: the socket goes away before we end the response. */
  disconnect(): void {
    this.destroyed = true
    this.emit('close')
  }

  events(): SSEEvent[] {
    return this.body
      .split('\n\n')
      .filter((frame) => frame.trim())
      .map((frame) => {
        const lines = frame.split('\n')
        const event = (lines.find((l) => l.startsWith('event:')) ?? '').replace('event:', '').trim()
        const data = lines
          .filter((l) => l.startsWith('data:'))
          .map((l) => l.replace(/^data: ?/, ''))
          .join('\n')
        let parsed: Record<string, unknown>
        try {
          parsed = JSON.parse(data) as Record<string, unknown>
        } catch {
          parsed = { raw: data }
        }
        return { event, data: parsed }
      })
  }

  eventsOf(type: string): SSEEvent[] {
    return this.events().filter((e) => e.event === type)
  }
}

export interface RecordedCall {
  url: string
  method: string
  headers: Record<string, string>
  body: Record<string, unknown>
}

type Reply =
  | { kind: 'json'; status: number; body: unknown; headers?: Record<string, string> }
  | { kind: 'reject'; error: Error }
  | { kind: 'fn'; build: (call: RecordedCall) => { status: number; body: unknown; delayMs?: number } }
  | { kind: 'stall' }

/**
 * The Python AI service, reached through the global `fetch` the controller's
 * AI command uses. Streaming calls get a live body the test writes frames to;
 * other calls get the reply registered for their path.
 */
export class FakeAIBackend {
  readonly calls: RecordedCall[] = []
  /** The abort signal each call in `calls` was made with, at the same index. */
  readonly signals: Array<AbortSignal | undefined> = []
  /** Runs as each request reaches the service, before it is answered; lets a test change the world mid-turn. */
  onRequest?: () => void
  private controller: ReadableStreamDefaultController<Uint8Array> | null = null
  private streamReply: Reply | null = null
  private stallStreamOpen = false
  private readonly replies: Array<{ path: RegExp; reply: Reply }> = []
  private readonly encoder = new TextEncoder()

  install(): void {
    // A stream a test leaves open would keep the run's 60 s heartbeat (keepRunAlive) alive after the test, and
    // it logs into whichever test file runs next. The heartbeat is covered in utils.persistence.test.ts.
    if (!(searchUtils.keepRunAlive as { restore?: unknown }).restore) sinon.stub(searchUtils, 'keepRunAlive')
    sinon.stub(globalThis, 'fetch').callsFake((input: string | URL | Request, init?: RequestInit) => {
      // As fetch does, a signal aborted beforehand sends nothing.
      if (init?.signal?.aborted) return Promise.reject(init.signal.reason as Error)
      const url = input instanceof Request ? input.url : input.toString()
      this.onRequest?.()
      const rawBody = typeof init?.body === 'string' ? init.body : '{}'
      const headers = Object.fromEntries(new Headers(init?.headers).entries())
      this.calls.push({ url, method: init?.method ?? 'GET', headers, body: JSON.parse(rawBody) as Record<string, unknown> })
      this.signals.push(init?.signal ?? undefined)
      const registered = this.replies.find((r) => r.path.test(url))
      if (registered?.reply.kind === 'fn') {
        const { status, body, delayMs = 0 } = registered.reply.build(this.calls[this.calls.length - 1] as RecordedCall)
        const response = new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
        if (delayMs === 0) return Promise.resolve(response)
        return new Promise<Response>((resolve, reject) => {
          if (Number.isFinite(delayMs)) setTimeout(() => resolve(response), delayMs)
          init?.signal?.addEventListener('abort', () => reject(init.signal?.reason as Error))
        })
      }
      if (registered?.reply.kind === 'stall') {
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(init.signal?.reason as Error))
        })
      }
      const isStream = /\/stream(\?|$)/.test(url)
      if (isStream && this.stallStreamOpen) {
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(new DOMException('This operation was aborted', 'AbortError')))
        })
      }
      const reply = registered?.reply ?? (isStream ? this.streamReply : null)
      if (reply?.kind === 'reject') return Promise.reject(reply.error)
      if (reply?.kind === 'json') {
        return Promise.resolve(
          new Response(JSON.stringify(reply.body), { status: reply.status, headers: { 'content-type': 'application/json', ...reply.headers } }),
        )
      }
      if (!isStream) {
        return Promise.resolve(new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } }))
      }
      const body = new ReadableStream<Uint8Array>({
        start: (controller) => {
          this.controller = controller
        },
      })
      init?.signal?.addEventListener('abort', () => {
        this.controller?.error(new DOMException('This operation was aborted', 'AbortError'))
      })
      return Promise.resolve(new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } }))
    })
  }

  /** Answer any request whose URL matches `path` with this JSON status and body. */
  reply(path: RegExp, status: number, body: unknown, headers: Record<string, string> = {}): void {
    this.replies.push({ path, reply: { kind: 'json', status, body, headers } })
  }

  /** Answer matching requests by looking at each one (for example, by who is asking), after `delayMs` (`Infinity`: never). */
  replyWith(path: RegExp, build: (call: RecordedCall) => { status: number; body: unknown; delayMs?: number }): void {
    this.replies.push({ path, reply: { kind: 'fn', build } })
  }

  /** Requests whose URL matches `path` never get an answer; only their signal ends them, with its reason, as fetch does. */
  stall(path: RegExp): void {
    this.replies.push({ path, reply: { kind: 'stall' } })
  }

  /** Forget every registered reply, so the next turn of a multi-turn test can answer differently. */
  resetReplies(): void {
    this.replies.length = 0
  }

  /** Stream requests never get a response (the AI service is still thinking about whether to answer); only an abort ends them. */
  stallOpen(): void {
    this.stallStreamOpen = true
  }

  /** The next stream request is refused before any frame is sent. */
  refuseStream(status: number, body: unknown): void {
    this.streamReply = { kind: 'json', status, body }
  }

  /** The next requests fail at the network layer (service down or unreachable). */
  failNetwork(path: RegExp, error: Error): void {
    this.replies.push({ path, reply: { kind: 'reject', error } })
  }

  get streamCalls(): RecordedCall[] {
    return this.calls.filter((c) => /\/stream(\?|$)/.test(c.url))
  }

  sendRaw(text: string): void {
    this.controller?.enqueue(this.encoder.encode(text))
  }

  send(type: string, fields: Record<string, unknown> = {}): void {
    this.sendRaw(`event: ${type}\ndata: ${JSON.stringify({ type, ...fields })}\n\n`)
  }

  finish(): void {
    this.controller?.close()
  }

  breakConnection(error: Error): void {
    this.controller?.error(error)
  }
}

/** Lets queued stream chunks, listeners and saves run to completion. */
export const settle = async (rounds = 5): Promise<void> => {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise((resolve) => setImmediate(resolve))
  }
}

/** Waits until the AI service got its `count`th streaming request: a turn first checks the history it sends. */
export const streamCalled = async (ai: FakeAIBackend, count: number): Promise<void> => {
  for (let i = 0; i < 1000 && ai.streamCalls.length < count; i += 1) await new Promise((resolve) => setImmediate(resolve))
  await settle()
}

export const oid = (): Types.ObjectId => new mongoose.Types.ObjectId()
