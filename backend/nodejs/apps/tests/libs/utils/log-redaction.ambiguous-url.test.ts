import { expect } from 'chai'
import {
  redactSecretsInText,
  redactSensitiveQueryParams,
} from '../../../src/libs/utils/log-redaction.utils'

/**
 * The cases of backend/python/tests/unit/utils/test_url_redaction_userinfo.py
 * (DISAGREE, SHOWN, SECRET_SHAPES and the mixed-case / quote cases), run
 * against the Node redactor.
 *
 * A browser ends the authority at the first `/ ? # \`; a lenient parser reads
 * the last `@` of the whole remainder as the end of the user info. When a
 * later `@` could end the user info the two readings disagree about the host,
 * so a pass that keeps part of the URL cannot tell what is a password: the
 * whole URL is shown as `<redacted-url>`.
 */
const REDACTED_URL = '<redacted-url>'

// A later `@` could end the user info. Every example from the review threads.
const DISAGREE = [
  'https://us/er:hunter2@host.example/v1',
  'https://us%2Fer:hunter2?x@host.example/v1',
  'https://us%2Fer?x@host.example/v1',
  'https://us%2Fer:hunter2:8080/v1',
  'https://user:hunter2?x@host.example/v1',
  'https://user:hunter2#x@10.0.0.5/v1',
  'https://user:hunter2/x@10.0.0.5/v1',
  'https://tok3n:1234?x@host.example/v1',
  'https://tok3n:1234/x@host.example/v1',
  'https://tok3n:1234#x@10.0.0.5/v1',
  'https://tok3n:1234?x@[fd00::5]/v1',
  'https://tok3n:1234/x@localhost',
  'https://tok3n?x@host.example/v1',
  'https://tok3n?x@host',
  'https://tok3n#@host.example/v1',
  'https://tok3n?@[fd00::5]/',
  'https://admin:123456#@host.example/',
  'https://admin:123456?x@host.example/v1',
  'https://alice@gmail.com:1234/extra@host.example/v1',
  'https://user:1234/x@my_db.local/v1',
  'https://user:1234?x@my_db.local/v1',
  'https://user:1234/x@host.example./v1',
  'https://admin:1/secret@postgres/db',
  'https://host.example:8080/a@b',
  'https://user:1234?email=a@host.example/v1',
  'https://user:8080?ssl=true@db.internal/app',
  'https://user:1234?x=@host.example/v1',
  'https://user:65536?x=1@host.example/v1',
  'https://user:1234?x%40host.example/v1',
  'https://user:1234/x%40host.example/v1',
  'https://user:1234/x%2540host.example/v1',
  'https://host.example:8080?email=a@b.com',
  'https://[fe80::1%25eth0]/x:y@host.example',
  'http://user:/=tok3n%23@localhost/v1',
  'http://user:/tok3n=@intranet/v1',
  'http://user:/&tok3n=%40@10.0.0.5/v1',
  'http://user:@tok3n?=@10.0.0.5/v1',
  'http://user:/tok3n#=@localhost/v1',
  'ftp://tok3n:hunter2:8080/v1?api_key=sk-secret-token',
]

// The port or host is not one, or the parsers read the authority differently.
const NOT_A_HOST = [
  'http://host:8080x/v1',
  'http://host:99999/v1',
  'http://host:${PORT}/x',
  'https://b%C3%BCcher.example/',
  'https://tok3n\\@host.example/',
]

const SECRETS = [
  '1234',
  '8080',
  '65536',
  'hunter2',
  'tok3n',
  'us%2F',
  'sk-secret-token',
  '123456',
  'admin',
  'alice',
  'my_db',
  'postgres',
]

// Both readings agree: kept as they are, apart from a user-info password.
const ORDINARY = [
  'https://host/p?email=a@b.com',
  'https://medium.com/@alice/post',
  'http://localhost:8080/v1',
  'https://a.com/x@y.com/p',
  'https://[fe80::1]/@alice/a@b',
  'https://host/a%40b',
  'https://host/x?redirect=https://a@b',
]

// A quote, `)` or `](` inside a password or token never ends the URL early.
const SECRET_SHAPES = [
  "'https://user:pa'SECRET@db.example/x'",
  '"https://user:pa"SECRET@db.example/x"',
  "'https://user:pa'SECRET@db.example/x'.",
  "'https://u:p'x'y'SECRET@h.example/'",
  "https://user:pa'SECRET@db.example/x",
  'https://host/p?token=ab(SECRET',
  'https://host/p?token=ab](SECRET',
  'https://host/p?api_key=ab](SECRET@x',
  'https://user:ab](SECRET@host.example/x',
  'https://user:ab](SECRET@host.example/x"',
  '[x](https://user:ab](SECRET@host.example/x)',
  'https://host/p?q=a](b&sig=SECRET',
  'https://host/p?token=[SECRET',
  "'https://host/p?token=a'SECRET'",
  "note 'https://user:it's-SECRET@host/x' end",
  '{"url":"https://example.com/cb?code=ab\\"cdSECRET","n":1}',
  'https://host/x](?token=SECRET)',
  '"https://us"er:SECRET@host/x"',
  'https://us](er:SECRET@host/x',
  'https://us/er](name:SECRET@host/x',
]

const MIXED_CASE = [
  'HTTPS://us/er:hunter2@host/x',
  'Http://user:1234?email=a@host.example/v1',
  'https://us"er:hunter2@host.example/v1',
  "https://us'er:hunter2@host.example/v1",
  'https://us)er:hunter2@host.example/v1',
  'HTTP://us"er:hunter2@host.example/v1.',
]

describe('log-redaction.utils: a URL whose readings disagree about the host', () => {
  const entries: Array<[string, (text: string) => string]> = [
    ['redactSecretsInText', redactSecretsInText],
    ['redactSensitiveQueryParams', redactSensitiveQueryParams],
  ]

  for (const [name, entry] of entries) {
    describe(name, () => {
      for (const url of [...DISAGREE, ...NOT_A_HOST]) {
        it(`redacts the whole URL ${url}`, () => {
          expect(entry(url)).to.equal(REDACTED_URL)
        })
      }

      for (const url of DISAGREE) {
        it(`shows no part of the user info of ${url}`, () => {
          const out = entry(`GET ${url} failed`)
          for (const secret of SECRETS) expect(out).to.not.include(secret)
        })
      }

      for (const url of ORDINARY) {
        it(`keeps the ordinary URL ${url}`, () => {
          const out = entry(`see ${url}.`)
          expect(out).to.not.include(REDACTED_URL)
          expect(out).to.include(url.split('?')[0])
        })
      }

      for (const text of SECRET_SHAPES) {
        it(`leaks no secret from ${text}`, () => {
          expect(entry(text)).to.not.include('SECRET')
          expect(entry(`error: ${text} (retry)`)).to.not.include('SECRET')
        })
      }

      for (const text of MIXED_CASE) {
        it(`hides the password of ${text}`, () => {
          const out = entry(text)
          expect(out).to.not.include('hunter2')
          expect(out).to.not.include('1234')
        })
      }
    })
  }

  describe('redactSecretsInText', () => {
    it('keeps the host of a URL in prose when punctuation follows', () => {
      const cases: Array<[string, string]> = [
        [
          'Failed to connect to http://localhost:8080.',
          'Failed to connect to http://localhost:8080.',
        ],
        [
          'endpoints: http://10.0.0.5:9200, http://10.0.0.6:9200; retrying',
          'endpoints: http://10.0.0.5:9200, http://10.0.0.6:9200; retrying',
        ],
        ['(http://host:8080) and [http://host:8080]', '(http://host:8080) and [http://host:8080]'],
        ['GET https://host.example:8443/x: 500', 'GET https://host.example:8443/x: 500'],
        ['see http://[::1]', 'see http://[::1]'],
        ['see http://[::1].', 'see http://[::1].'],
        ['see <http://[::1]>', 'see <http://[::1]>'],
        ['[http://[::1]:8080]', '[http://[::1]:8080]'],
        ['GET HTTPS://Example.COM/Path 200', 'GET HTTPS://Example.COM/Path 200'],
      ]
      for (const [text, shown] of cases) {
        expect(redactSecretsInText(text), text).to.equal(shown)
      }
    })

    it('puts the marker where the URL was and keeps the prose around it', () => {
      expect(
        redactSecretsInText('see https://us/er:hunter2@host.example/v1.'),
      ).to.equal(`see ${REDACTED_URL}.`)
      expect(
        redactSecretsInText('(see https://us/er:hunter2@host.example/v1)'),
      ).to.equal(`(see ${REDACTED_URL})`)
    })

    it('redacts each URL of a line on its own', () => {
      expect(
        redactSecretsInText(
          'a https://us/er:hunter2@h/x b http://localhost:8080/ok c https://tok3n?x@host d',
        ),
      ).to.equal(`a ${REDACTED_URL} b http://localhost:8080/ok c ${REDACTED_URL} d`)
    })
  })
})
