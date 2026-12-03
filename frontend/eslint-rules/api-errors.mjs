/**
 * Lint rules that keep a caught API failure's real reason on screen.
 *
 * `apiClient` rejects with a `ProcessedError` (`lib/api/api-error.ts`): a plain
 * object, not an `Error` or an `AxiosError`, and it has already toasted the
 * server's reason. Only one toast shows at a time. So in a `catch`:
 * - `err instanceof Error ? err.message : fallback` always takes the fallback;
 * - `isAxiosError(err)`, `err instanceof AxiosError` and `err.response.data`
 *   never match;
 * - a `toast.error(...)` that ignores `err` replaces the toast that said why.
 *
 * Each rule looks only at a caught value: a `catch (err)` parameter, the
 * parameter of a `.catch(fn)` / `.then(_, fn)` rejection handler, or a variable
 * that copies one (`const e = err as Foo`). A value that is not an API failure
 * (JSON.parse, a FileReader, a browser API) gets
 * `// eslint-disable-next-line api-errors/<rule> -- <reason>`.
 */

function unwrap(node) {
  let n = node;
  while (
    n &&
    (n.type === 'TSAsExpression' ||
      n.type === 'TSNonNullExpression' ||
      n.type === 'TSTypeAssertion' ||
      n.type === 'TSSatisfiesExpression' ||
      n.type === 'ChainExpression')
  ) {
    n = n.expression;
  }
  return n;
}

function findVariable(sourceCode, node) {
  for (let scope = sourceCode.getScope(node); scope; scope = scope.upper) {
    const variable = scope.set.get(node.name);
    if (variable) return variable;
  }
  return undefined;
}

/** The function handles a rejection: `p.catch(fn)` or `p.then(ok, fn)`. */
function isRejectionHandler(fn) {
  const call = fn.parent;
  if (!call || call.type !== 'CallExpression' || call.callee.type !== 'MemberExpression') return false;
  const prop = call.callee.property;
  const name = prop.type === 'Identifier' && !call.callee.computed ? prop.name : undefined;
  if (name === 'catch') return call.arguments[0] === fn;
  if (name === 'then') return call.arguments[1] === fn;
  return false;
}

/** The catch or rejection-handler binding `variable` holds, following copies; undefined if none. */
function caughtOrigin(sourceCode, variable, depth = 0) {
  if (!variable || depth > 3) return undefined;
  for (const def of variable.defs) {
    if (def.type === 'CatchClause') return variable;
    if (def.type === 'Parameter' && isRejectionHandler(def.node) && def.node.params[0] === def.name) return variable;
    if (def.type === 'Variable' && def.node.id.type === 'Identifier' && def.node.init) {
      const init = unwrap(def.node.init);
      if (init.type !== 'Identifier') continue;
      const origin = caughtOrigin(sourceCode, findVariable(sourceCode, init), depth + 1);
      if (origin) return origin;
    }
  }
  return undefined;
}

/** The caught binding `node` (after `as`, `!`) holds, or undefined. */
function caughtOriginOf(sourceCode, node) {
  const n = unwrap(node);
  if (!n || n.type !== 'Identifier') return undefined;
  return caughtOrigin(sourceCode, findVariable(sourceCode, n));
}

/** `node` (after `as`, `!`) is a caught value. */
function isCaught(sourceCode, node) {
  return caughtOriginOf(sourceCode, node) !== undefined;
}

function propertyName(member) {
  if (member.computed) return member.property.type === 'Literal' ? String(member.property.value) : undefined;
  return member.property.type === 'Identifier' ? member.property.name : undefined;
}

/** Does `tree` read `.message` of the caught binding `origin` (directly or through a copy)? */
function readsMessageOf(sourceCode, tree, origin) {
  const visitorKeys = sourceCode.visitorKeys;
  let found = false;
  const visit = (node) => {
    if (found || !node || typeof node.type !== 'string') return;
    if (
      node.type === 'MemberExpression' &&
      propertyName(node) === 'message' &&
      caughtOriginOf(sourceCode, node.object) === origin
    ) {
      found = true;
      return;
    }
    for (const key of visitorKeys[node.type] ?? []) {
      const child = node[key];
      if (Array.isArray(child)) child.forEach(visit);
      else visit(child);
    }
  };
  visit(tree);
  return found;
}

const noErrorMessageFallback = {
  meta: {
    type: 'problem',
    docs: {
      description:
        'Disallow `err instanceof Error ? err.message : fallback` on a caught value: an API failure is a ProcessedError (a plain object), so the fallback always wins.',
    },
    schema: [],
    messages: {
      instanceofMessage:
        'A caught API failure is a ProcessedError, not an Error, so this always shows the fallback. Use getUserFacingErrorMessage(err, fallback) from @/lib/api/api-error (or toastApiFailure(err, title, fallback) from @/lib/api for a toast).',
    },
  },
  create(context) {
    const { sourceCode } = context;
    function check(node, test, branches) {
      const t = unwrap(test);
      if (!t || t.type !== 'BinaryExpression' || t.operator !== 'instanceof') return;
      if (t.right.type !== 'Identifier' || t.right.name !== 'Error') return;
      const origin = caughtOriginOf(sourceCode, t.left);
      if (!origin) return;
      if (branches.some((b) => readsMessageOf(sourceCode, b, origin))) {
        context.report({ node, messageId: 'instanceofMessage' });
      }
    }
    return {
      ConditionalExpression(node) {
        check(node, node.test, [node.consequent]);
      },
      LogicalExpression(node) {
        if (node.operator === '&&') check(node, node.left, [node.right]);
      },
    };
  },
};

const noAxiosErrorShape = {
  meta: {
    type: 'problem',
    docs: {
      description:
        'Disallow reading a caught value as an AxiosError (`isAxiosError(err)`, `err instanceof AxiosError`, `err.response.data`): apiClient rejects with a ProcessedError.',
    },
    schema: [],
    messages: {
      isAxiosError:
        'apiClient rejects with a ProcessedError, never an AxiosError, so this never matches. Read the reason with getUserFacingErrorMessage(err, fallback) and the status, code or body with apiErrorStatus / apiErrorCode / apiErrorBody from @/lib/api/caught-api-error (they read publicAuthClient AxiosErrors too).',
      responseData:
        'A caught apiClient failure is a ProcessedError: it has no `response`. Use getUserFacingErrorMessage(err, fallback), or err.statusCode / err.details / apiErrorBody(err) from @/lib/api/caught-api-error.',
    },
  },
  create(context) {
    const { sourceCode } = context;
    return {
      CallExpression(node) {
        const callee = node.callee;
        const name =
          callee.type === 'Identifier'
            ? callee.name
            : callee.type === 'MemberExpression'
              ? propertyName(callee)
              : undefined;
        if (name === 'isAxiosError' && node.arguments[0] && isCaught(sourceCode, node.arguments[0])) {
          context.report({ node, messageId: 'isAxiosError' });
        }
      },
      BinaryExpression(node) {
        if (
          node.operator === 'instanceof' &&
          node.right.type === 'Identifier' &&
          node.right.name === 'AxiosError' &&
          isCaught(sourceCode, node.left)
        ) {
          context.report({ node, messageId: 'isAxiosError' });
        }
      },
      MemberExpression(node) {
        // `<caught>.response.data` / `<caught>.response?.data`
        if (propertyName(node) !== 'data') return;
        const inner = unwrap(node.object);
        if (!inner || inner.type !== 'MemberExpression' || propertyName(inner) !== 'response') return;
        if (isCaught(sourceCode, inner.object)) context.report({ node, messageId: 'responseData' });
      },
    };
  },
};

function isFunction(node) {
  return (
    node.type === 'FunctionExpression' ||
    node.type === 'ArrowFunctionExpression' ||
    node.type === 'FunctionDeclaration'
  );
}

function isErrorVariant(objectExpression) {
  return (
    objectExpression &&
    objectExpression.type === 'ObjectExpression' &&
    objectExpression.properties.some(
      (p) =>
        p.type === 'Property' &&
        !p.computed &&
        ((p.key.type === 'Identifier' && p.key.name === 'variant') ||
          (p.key.type === 'Literal' && p.key.value === 'variant')) &&
        p.value.type === 'Literal' &&
        p.value.value === 'error',
    )
  );
}

/** `toast.error(...)`, `addToast({ variant: 'error', ... })`, `showToast({ variant: 'error' })`. */
function isErrorToastCall(node) {
  if (node.type !== 'CallExpression') return false;
  const callee = node.callee;
  if (
    callee.type === 'MemberExpression' &&
    propertyName(callee) === 'error' &&
    unwrap(callee.object)?.type === 'Identifier' &&
    /toast/i.test(unwrap(callee.object).name)
  ) {
    return true;
  }
  const name =
    callee.type === 'Identifier' ? callee.name : callee.type === 'MemberExpression' ? propertyName(callee) : undefined;
  return !!name && /^(addToast|showToast)$/.test(name) && isErrorVariant(node.arguments[0]);
}

/** First error-toast call in `body`, not looking inside nested functions. */
function findErrorToast(body, visitorKeys) {
  let found;
  const visit = (node) => {
    if (found || !node || typeof node.type !== 'string') return;
    if (node !== body && isFunction(node)) return;
    if (isErrorToastCall(node)) {
      found = node;
      return;
    }
    for (const key of visitorKeys[node.type] ?? []) {
      const child = node[key];
      if (Array.isArray(child)) child.forEach(visit);
      else visit(child);
    }
  };
  visit(body);
  return found;
}

const noToastWithoutError = {
  meta: {
    type: 'problem',
    docs: {
      description:
        'Disallow an error toast in a catch (or rejection handler) that never uses the caught error: it replaces the API client toast that showed the server reason.',
    },
    schema: [],
    messages: {
      toastWithoutError:
        'This error toast ignores the caught error and replaces the API client toast that showed the server reason (one toast shows at a time). Use toastApiFailure(err, title, fallback) from @/lib/api.',
    },
  },
  create(context) {
    const { sourceCode } = context;
    const keys = sourceCode.visitorKeys;
    function check(param, body, owner) {
      if (param && usesParamOf(owner)) return;
      const call = findErrorToast(body, keys);
      if (call) context.report({ node: call, messageId: 'toastWithoutError' });
    }
    // Every binding of the parameter, destructured ones included.
    function usesParamOf(owner) {
      return sourceCode
        .getDeclaredVariables(owner)
        .filter((v) => v.defs.some((d) => d.type === 'CatchClause' || d.type === 'Parameter'))
        .some((v) => v.references.length > 0);
    }
    return {
      CatchClause(node) {
        check(node.param, node.body, node);
      },
      'ArrowFunctionExpression, FunctionExpression'(node) {
        if (!isRejectionHandler(node)) return;
        check(node.params[0], node.body, node);
      },
    };
  },
};

const plugin = {
  meta: { name: 'api-errors' },
  rules: {
    'no-error-message-fallback': noErrorMessageFallback,
    'no-axios-error-shape': noAxiosErrorShape,
    'no-toast-without-error': noToastWithoutError,
  },
};

export default plugin;
