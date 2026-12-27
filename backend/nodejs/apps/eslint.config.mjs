import eslint from '@eslint/js';
import tseslint from 'typescript-eslint';
import eslintPluginPrettier from 'eslint-plugin-prettier/recommended';
import { domainBoundaryConfig } from './eslint.boundaries.mjs';

const SHARP_IMPORT = {
  name: 'sharp',
  message:
    'Import sharp from src/libs/utils/image.utils so decoding stays limited to JPEG, PNG, WebP and GIF.',
};

const TELEMETRY_IMPORT = {
  // The OpenTelemetry library is not the usage telemetry plug-in; which files may
  // import it is checked by tests/architecture/telemetry-is-a-plugin.test.ts.
  group: ['*telemetry*', '!@opentelemetry'],
  caseSensitive: false,
  message:
    'Application code must not import telemetry: emit a platform event (src/libs/platform-events) and let the plug-in in src/plugins/telemetry listen.',
};

export default tseslint.config(
  // Base recommended rules
  eslint.configs.recommended,

  // Strict type-checked rules (compiled-language strictness)
  ...tseslint.configs.strictTypeChecked,

  // Prettier (must be last to override formatting rules)
  eslintPluginPrettier,

  // Global settings
  {
    languageOptions: {
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
  },

  // Rules for all TypeScript files
  {
    files: ['src/**/*.ts'],
    rules: {
      'prettier/prettier': 'error',

      // --- Return type enforcement (like compiled languages) ---
      '@typescript-eslint/explicit-function-return-type': [
        'error',
        {
          allowExpressions: true,
          allowTypedFunctionExpressions: true,
          allowHigherOrderFunctions: true,
          allowDirectConstAssertionInArrowFunctions: true,
        },
      ],
      '@typescript-eslint/explicit-module-boundary-types': 'error',

      // --- Exhaustiveness (like Rust match) ---
      '@typescript-eslint/switch-exhaustiveness-check': 'error',

      // --- Type assertion control (no unsafe object literal casts) ---
      '@typescript-eslint/consistent-type-assertions': [
        'error',
        {
          assertionStyle: 'as',
          objectLiteralTypeAssertions: 'never',
        },
      ],

      // --- Boolean strictness (like Go — no truthy/falsy implicit coercion) ---
      '@typescript-eslint/strict-boolean-expressions': [
        'warn',
        {
          allowString: false,
          allowNumber: false,
          allowNullableObject: true,
          allowNullableBoolean: true,
          allowNullableString: false,
          allowNullableNumber: false,
          allowAny: false,
        },
      ],

      // --- Gradual adoption (warn, not error) ---
      '@typescript-eslint/restrict-template-expressions': 'warn',
      '@typescript-eslint/restrict-plus-operands': 'warn',
      '@typescript-eslint/no-confusing-void-expression': 'warn',
      '@typescript-eslint/prefer-nullish-coalescing': 'warn',
      '@typescript-eslint/prefer-optional-chain': 'warn',
      // New in typescript-eslint 8.73 (strictTypeChecked); warn until the existing findings are worked through.
      '@typescript-eslint/no-unsafe-class-instance-assignment': 'warn',

      // --- Keep explicit types — we WANT them (compiled-language style) ---
      '@typescript-eslint/no-inferrable-types': 'off',

      // --- inversify DI requires classes decorated with @injectable() ---
      '@typescript-eslint/no-extraneous-class': 'off',

      // --- Dead code & unused symbols ---
      '@typescript-eslint/no-unused-vars': [
        'error',
        {
          args: 'after-used',
          argsIgnorePattern: '^_',
          varsIgnorePattern: '^_',
          caughtErrorsIgnorePattern: '^_',
        },
      ],
      'no-unreachable': 'error',
    },
  },

  // Tests stub and fake with `any`, assert with chai expressions and keep their own formatting; the rules that
  // catch real mistakes (unused symbols, floating promises, misused promises) still apply.
  {
    files: ['tests/**/*.ts'],
    rules: {
      'prettier/prettier': 'off',
      '@typescript-eslint/no-explicit-any': 'off',
      '@typescript-eslint/no-unsafe-argument': 'off',
      '@typescript-eslint/no-unsafe-assignment': 'off',
      '@typescript-eslint/no-unsafe-call': 'off',
      '@typescript-eslint/no-unsafe-member-access': 'off',
      '@typescript-eslint/no-unsafe-return': 'off',
      '@typescript-eslint/no-unused-expressions': 'off',
      '@typescript-eslint/require-await': 'off',
      '@typescript-eslint/no-non-null-assertion': 'off',
      '@typescript-eslint/unbound-method': 'off',
      '@typescript-eslint/no-confusing-void-expression': 'off',
      '@typescript-eslint/no-require-imports': 'off',
      '@typescript-eslint/no-dynamic-delete': 'off',
      // the change-stream resume token is a driver Timestamp whose `high` part is read on purpose
      '@typescript-eslint/no-deprecated': 'off',
      // Style rules that flag how tests log, build messages and stub: not worth rewriting every catch callback and template.
      '@typescript-eslint/use-unknown-in-catch-callback-variable': 'off',
      '@typescript-eslint/restrict-template-expressions': 'off',
      '@typescript-eslint/no-unnecessary-condition': 'off',
      '@typescript-eslint/no-unnecessary-type-assertion': 'off',
      '@typescript-eslint/no-unsafe-enum-assignment': 'off',
    },
  },

  // sharp's loader allowlist is applied when image.utils is imported.
  // Every other file must go through that module so a new decode site
  // cannot skip it.
  //
  // Telemetry is a plug-in (src/plugins/telemetry) that an image can be built
  // without. Application code announces platform events and never imports it;
  // only the generated plug-in list may name it.
  //
  // One rule holds both restrictions: a later block replaces an earlier
  // block's options for the same rule instead of adding to them.
  {
    files: ['src/**/*.ts'],
    ignores: [
      'src/libs/utils/image.utils.ts',
      'src/plugins/telemetry/**',
      'src/plugins/telemetry-push/**',
      'src/plugins.generated.ts',
    ],
    rules: {
      'no-restricted-imports': [
        'error',
        { paths: [SHARP_IMPORT], patterns: [TELEMETRY_IMPORT] },
      ],
    },
  },
  {
    files: ['src/libs/utils/image.utils.ts'],
    rules: {
      'no-restricted-imports': ['error', { patterns: [TELEMETRY_IMPORT] }],
    },
  },
  {
    files: [
      'src/plugins/telemetry/**/*.ts',
      'src/plugins/telemetry-push/**/*.ts',
      'src/plugins.generated.ts',
    ],
    rules: {
      'no-restricted-imports': ['error', { paths: [SHARP_IMPORT] }],
    },
  },

  // The MongoDB-to-PostgreSQL migration reads raw, untyped documents from the driver and rebuilds them from JSON rows: values are
  // `unknown` by nature and are stringified or asserted on purpose. The rules below add noise there and no safety.
  {
    files: [
      'src/scripts/docstore-migrate/**/*.ts',
      'src/libs/repositories/import.ts',
    ],
    rules: {
      '@typescript-eslint/no-base-to-string': 'off',
      '@typescript-eslint/consistent-type-assertions': 'off',
      '@typescript-eslint/no-unsafe-member-access': 'off',
      '@typescript-eslint/no-unsafe-assignment': 'off',
      '@typescript-eslint/no-unsafe-return': 'off',
      '@typescript-eslint/no-unsafe-argument': 'off',
      '@typescript-eslint/strict-boolean-expressions': 'off',
      '@typescript-eslint/explicit-module-boundary-types': 'off',
      '@typescript-eslint/no-dynamic-delete': 'off',
    },
  },

  // A plain Error thrown while handling a request is answered as a 500 "Something went wrong on PipesHub's side", even
  // when the caller's request or the data it named is the cause. Controllers throw an HttpError subclass
  // (BadRequestError, NotFoundError, ConflictError, ...) instead; a genuine server fault is disabled on its line,
  // with the reason.
  {
    files: ['src/**/controller/**/*.ts', 'src/**/controllers/**/*.ts'],
    rules: {
      'no-restricted-syntax': [
        'error',
        {
          // `throw Error('...')` without `new` builds the same plain Error.
          selector:
            "ThrowStatement > :matches(NewExpression, CallExpression)[callee.name='Error']",
          message:
            'A plain Error becomes a 500 with the infrastructure sentence. Throw the HttpError subclass for the status (libs/errors/http.errors.ts), or disable this line with the reason when it is a server fault.',
        },
      ],
    },
  },

  // Domain folders must not import the HTTP layer, schemas or controllers
  domainBoundaryConfig,

  // Ignore patterns
  {
    ignores: [
      'dist/**',
      'node_modules/**',
      '**/*.js',
      '**/*.mjs',
      'src/modules/agent-harness/contracts/generated/**',
      'src/modules/agent-harness/contracts/vectors/**',
      'src/modules/control-plane/**/*.generated.ts',
      'src/modules/dashboards/contract/generated/**',
    ],
  },
);
