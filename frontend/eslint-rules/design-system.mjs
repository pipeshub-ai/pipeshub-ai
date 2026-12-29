/**
 * Lint rules that keep screens on the design system (docs/design-system.md).
 *
 * - `no-raw-control`: Button, IconButton, Badge and Callout come from `app/components/ui/`, never
 *   straight from Radix, so one edit there changes all of them.
 * - `no-scale-text`: neutral text takes a role (`--text-secondary`), not a gray scale step.
 * - `no-typed-motion`: a transition or animation takes its time from a `--motion-*` role, which is
 *   also what turns it off under reduced motion; `transition: all` is never right.
 *
 * A case the kit cannot serve gets
 * `// eslint-disable-next-line design-system/<rule> -- <reason>`.
 */

const KIT = {
  Button: 'button',
  IconButton: 'icon-button',
  Badge: 'badge',
  Callout: 'notice',
};

/** The fixed text of a string or template (holes become a space), or undefined. */
function textOf(node) {
  if (node?.type === 'Literal' && typeof node.value === 'string') return node.value;
  if (node?.type === 'TemplateLiteral') return node.quasis.map((q) => q.value.cooked).join(' ');
  return undefined;
}

/** Every string a value can be: both arms of `a ? x : y`, and `x || y`. */
function stringsIn(node) {
  if (!node) return [];
  if (node.type === 'ConditionalExpression') return [...stringsIn(node.consequent), ...stringsIn(node.alternate)];
  if (node.type === 'LogicalExpression') return [...stringsIn(node.left), ...stringsIn(node.right)];
  if (node.type === 'TSAsExpression') return stringsIn(node.expression);
  const text = textOf(node);
  return text === undefined ? [] : [{ node, text }];
}

/** Calls `check(node, text)` for each string set on one of the style properties in `names`. */
function onStyleValue(names, check) {
  return {
    Property(node) {
      const key = node.key.type === 'Identifier' && !node.computed ? node.key.name : node.key.value;
      if (names.includes(key)) for (const s of stringsIn(node.value)) check(s.node, s.text, key);
    },
  };
}

const noRawControl = {
  meta: {
    type: 'problem',
    schema: [],
    messages: { raw: "Use {{name}} from '@/app/components/ui/{{file}}' (docs/design-system.md)." },
  },
  create(context) {
    return {
      ImportDeclaration(node) {
        if (node.source.value !== '@radix-ui/themes' || node.importKind === 'type') return;
        for (const s of node.specifiers) {
          const name = s.type === 'ImportSpecifier' && s.importKind !== 'type' ? s.imported.name : undefined;
          if (name && Object.hasOwn(KIT, name)) {
            context.report({
              node: s,
              messageId: 'raw',
              data: { name: name === 'Callout' ? 'Notice' : name, file: KIT[name] },
            });
          }
        }
      },
    };
  },
};

const noScaleText = {
  meta: {
    type: 'problem',
    schema: [],
    messages: { scale: 'Use a text role (--text-primary, --text-secondary, --text-tertiary), not {{step}}.' },
  },
  create(context) {
    return onStyleValue(['color'], (node, text) => {
      const step = /var\((--(?:gray|slate|olive)-a?\d+)\)/.exec(text)?.[1];
      if (step) context.report({ node, messageId: 'scale', data: { step } });
    });
  },
};

const noTypedMotion = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      all: 'Name the properties that move; never `transition: all`.',
      typed: 'Take the time from a --motion-* role (docs/design-system.md, Motion), not {{time}}.',
    },
  },
  create(context) {
    return onStyleValue(['transition', 'transitionDuration', 'animation', 'animationDuration'], (node, text, key) => {
      if (key === 'transition' && /(?:^|,)\s*all\b/.test(text)) context.report({ node, messageId: 'all' });
      // 0s and 0ms only switch motion off.
      const time = /(?<![\w.-])(?:\d*\.)?\d+m?s\b/.exec(text.replace(/(?<![\w.-])0m?s\b/g, ''))?.[0];
      if (time) context.report({ node, messageId: 'typed', data: { time } });
    });
  },
};

const plugin = {
  rules: {
    'no-raw-control': noRawControl,
    'no-scale-text': noScaleText,
    'no-typed-motion': noTypedMotion,
  },
};

export default plugin;
