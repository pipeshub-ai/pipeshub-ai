import Ajv from 'ajv'
import yaml from 'js-yaml'
import { readFileSync } from 'fs'
import { join } from 'path'

// The published spec's component schemas under a strict validator: OpenAPI 3.0 `nullable` is honoured, so a schema
// that documents null but cannot admit it fails here as it would in a client's response validator.

const SPEC = join(__dirname, '..', '..', '..', '..', 'src', 'modules', 'api-docs', 'pipeshub-openapi.yaml')
export const spec = yaml.load(readFileSync(SPEC, 'utf8')) as { components: { schemas: Record<string, any> } }

const ajv = new Ajv({ nullable: true, allErrors: true })
ajv.addSchema({ components: { schemas: spec.components.schemas } }, 'spec')

/** Null when `value` matches the schema at `pointer` (under `components/schemas`), else the validator's errors. */
export function schemaErrors(pointer: string, value: unknown): string | null {
  const validate = ajv.getSchema(`spec#/components/schemas/${pointer}`)
  if (!validate) throw new Error(`no schema ${pointer}`)
  return validate(value) ? null : JSON.stringify(validate.errors)
}

/** The same for a schema written in place, such as the one of an answer. */
export function inlineErrors(schema: unknown, value: unknown): string | null {
  const refs = JSON.parse(JSON.stringify(schema).replaceAll('"#/components/', '"spec#/components/')) as object
  const validate = ajv.compile(refs)
  return validate(value) ? null : JSON.stringify(validate.errors)
}
