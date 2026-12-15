type Json = Record<string, any>;

/**
 * Generated SDKs fill an optional field that has a `default` into every request, so on a
 * PUT or PATCH a default the server does not apply itself overwrites stored state the
 * caller never mentioned (an org-shared agent turned private by a rename).
 *
 * Each entry is an optional field whose default the server applies too when the field is
 * absent, so sending it changes nothing.
 */
export const SERVER_APPLIED_DEFAULTS: ReadonlySet<string> = new Set([
  // project.service.ts: `principalType ?? 'user'`.
  'PUT /projects/{projectId}/members: members[].principalType',
  // The sync section replaces scheduledConfig whole; schedule_config_mapper.ts reads a missing timezone as UTC.
  'PUT /connectors/{connectorId}/config: sync.scheduledConfig.timezone',
  'PUT /connectors/{connectorId}/config/filters-sync: sync.scheduledConfig.timezone',
  // connectionIdentityForwardingSchema: the zod defaults.
  'PUT /configurationManager/ai-models/connections/{connectionId}/identity-forwarding: mode',
  'PUT /configurationManager/ai-models/connections/{connectionId}/identity-forwarding: preset',
  'PUT /configurationManager/ai-models/connections/{connectionId}/identity-forwarding: serviceAuth',
  // identityPolicyBodySchema: the zod defaults.
  'PUT /configurationManager/ai-models/identity-policy: subjectSource',
  'PUT /configurationManager/ai-models/identity-policy: includeEmail',
  'PUT /configurationManager/ai-models/identity-policy: includeDisplayName',
  'PUT /configurationManager/ai-models/identity-policy: groups.enabled',
  'PUT /configurationManager/ai-models/identity-policy: groups.maxForwarded',
  'PUT /configurationManager/ai-models/identity-policy: pseudonymize',
  'PUT /configurationManager/ai-models/identity-policy: onMissingIdentity',
  'PUT /configurationManager/ai-models/identity-policy: queryEmbeddingIdentity',
  'PUT /configurationManager/ai-models/identity-policy: serviceIdentityPrefix',
  // updateProviderRequestSchema: `.default(false)`.
  'PUT /configurationManager/ai-models/providers/{modelType}/{modelKey}: isMultimodal',
  'PUT /configurationManager/ai-models/providers/{modelType}/{modelKey}: isReasoning',
  'PUT /configurationManager/ai-models/providers/{modelType}/{modelKey}: isDefault',
  // updateWebSearchProviderSchema: `.default(false)`.
  'PUT /configurationManager/web-search/providers/{providerKey}: isDefault',
]);

const resolve = (spec: Json, ref: string): Json | undefined =>
  ref
    .replace(/^#\//, '')
    .split('/')
    .reduce<any>((node, key) => node?.[key.replace(/~1/g, '/').replace(/~0/g, '~')], spec);

/** `METHOD /path: field.path` for every optional request-body field of a PUT or PATCH that has a `default`. */
export function updateBodyDefaults(spec: Json): string[] {
  const found = new Set<string>();
  const walk = (node: unknown, at: string, required: Set<string>, seen: Set<string>): void => {
    if (!node || typeof node !== 'object') return;
    const schema = node as Json;
    if (typeof schema.$ref === 'string') {
      if (seen.has(schema.$ref)) return;
      walk(resolve(spec, schema.$ref), at, required, new Set([...seen, schema.$ref]));
      return;
    }
    const own = new Set([...required, ...(Array.isArray(schema.required) ? schema.required : [])]);
    // `required` beside an allOf can name a field one of its members declares.
    for (const member of schema.allOf ?? []) walk(member, at, own, seen);
    for (const member of [...(schema.oneOf ?? []), ...(schema.anyOf ?? [])]) walk(member, at, new Set(), seen);
    for (const [name, value] of Object.entries<any>(schema.properties ?? {})) {
      const field = at.endsWith(': ') ? `${at}${name}` : `${at}.${name}`;
      const target =
        typeof value?.$ref === 'string' ? resolve(spec, value.$ref) : value;
      if (!own.has(name) && target && typeof target === 'object' && 'default' in target)
        found.add(field);
      walk(value, field, new Set(), seen);
    }
    if (schema.items) walk(schema.items, `${at}[]`, new Set(), seen);
    if (typeof schema.additionalProperties === 'object')
      walk(schema.additionalProperties, `${at}.*`, new Set(), seen);
  };
  for (const [path, ops] of Object.entries<any>(spec.paths ?? {})) {
    for (const method of ['put', 'patch']) {
      let body = ops?.[method]?.requestBody;
      if (typeof body?.$ref === 'string') body = resolve(spec, body.$ref);
      for (const media of Object.values<any>(body?.content ?? {}))
        walk(media?.schema, `${method.toUpperCase()} ${path}: `, new Set(), new Set());
    }
  }
  return [...found].sort();
}
