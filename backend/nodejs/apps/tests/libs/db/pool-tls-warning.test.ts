import { expect } from 'chai';
import fc from 'fast-check';
import { Client } from 'pg';
import sinon from 'sinon';
import {
  createPgPool,
  notePlaintext,
  plaintextRemoteWarning,
  TLS_EDGE_SPACE,
  TLS_ENV_VARS,
  tlsState,
} from '../../../src/libs/db/pool';
import { Logger } from '../../../src/libs/services/logger.service';
import { createMigratePool } from '../../../src/scripts/docstore-migrate/runtime';
import { envGuard } from '../../helpers/env-guard';
import { propertyRuns } from '../../support/harness/property-profile';

/** Clears every variable the classifier reads, from the list it reads them by. */
const clearTlsEnv = () => {
  for (const v of TLS_ENV_VARS) delete process.env[v];
};

const secret = 's3cretpw';
const url = (rest: string) => `postgresql://app:${secret}@${rest}`;

describe('tlsState (as node-pg connects)', () => {
  const env = envGuard();
  beforeEach(() => {
    env.snapshot();
    clearTlsEnv();
  });
  afterEach(() => env.restore());

  // node-pg's own resolution: the effective host and the last sslmode
  it('uses PGHOST when the URL names no host', () => {
    process.env.PGHOST = 'remote.example';
    expect(tlsState('postgresql:///x')).to.equal('plaintext');
  });

  it('uses ?host= over the authority host', () => {
    expect(tlsState('postgresql://localhost/x?host=remote-a.example')).to.equal(
      'plaintext',
    );
    expect(
      tlsState('postgresql://db.example/x?host=/var/run/postgresql'),
    ).to.equal('local');
  });

  it('reads a URL that WHATWG URL rejects through node-pg itself', () => {
    expect(tlsState('postgresql://app:pw@/x?host=db.remote.example')).to.equal(
      'plaintext',
    );
    expect(
      tlsState('postgresql://app:pw@/x?host=db.remote.example&sslmode=disable'),
    ).to.equal('disabled');
  });

  it('is unknown when node-pg cannot read the URL either, unless sslmode says', () => {
    expect(tlsState('postgresql://[bad/x')).to.equal('unknown');
    process.env.PGSSLMODE = 'require';
    expect(tlsState('postgresql://[bad/x')).to.equal('tls');
    process.env.PGSSLMODE = 'disable';
    expect(tlsState('postgresql://[bad/x')).to.equal('disabled');
  });

  it('keeps a bundled Compose URL quiet', () => {
    expect(
      tlsState(
        'postgresql://pipeshub_node_login:pw@pgbouncer:6432/pipeshub?sslmode=disable',
      ),
    ).to.equal('disabled');
  });

  it('reads the scheme case-insensitively, as node-pg does', () => {
    expect(tlsState('POSTGRESQL://db.example/x')).to.equal('plaintext');
    expect(tlsState('Postgres://db.example/x?sslmode=require')).to.equal('tls');
  });

  // what drivers (or SQLAlchemy, for the same URL in a Python service) read differently is unknown, whatever sslmode says
  it('is unknown for a repeated key, a fragment, a "%" in the host part or a key, or a service', () => {
    for (const u of [
      'postgresql://db.example/x?sslmode=require&sslmode=disable',
      'postgresql://db.example/x?sslmode=disable&sslmode=require',
      'postgresql:///x?host=localhost&host=db.example',
      'postgresql://app:pw@/x?host=db.example#?sslmode=disable',
      'postgresql://[bad/x#?sslmode=require',
      'postgresql://db.example/x?sslmode=require#f',
      'postgresql://%2Ftmp%2Cdb.example/x?sslmode=disable',
      'postgresql://app@x@db.example/x?sslmode=require',
      'postgresql://db.example/x?%73slmode=disable',
      'postgresql://db.example/x?service=remote&sslmode=require',
      // a control character anywhere, or whitespace at either end: drivers strip or keep it as they each see fit
      '\tpostgresql://db.example/x',
      ' postgresql://db.example/x?sslmode=require',
      'postgresql://db.example/x?sslmode=disable\n',
      'postgresql:///x?ho\nst=db.example',
      'post\tgresql://db.example/x?sslmode=require',
      'postgresql://db.example/x?sslmode=require\x00',
      'postgresql://db.ex\x7fample/x?sslmode=require',
      '\ufeffpostgresql://db.example/x?sslmode=require',
      'postgresql://db.example/x?sslmode=disable\ufeff',
    ])
      expect(tlsState(u), u).to.equal('unknown');
    process.env.PGSERVICE = 'remote';
    process.env.PGSSLMODE = 'require';
    expect(tlsState('postgresql://db.example/x')).to.equal('unknown');
  });

  // the same set as EDGE_SPACE in tls.py, whose test checks it against Python's str.isspace
  it('makes each edge character that trim() removes, and only those, unknown at either end', () => {
    const trimmed: string[] = [];
    for (let c = 0; c < 0x10000; c++) {
      const ch = String.fromCharCode(c);
      if (!/\p{Cc}/u.test(ch) && ch.trim() === '') trimmed.push(ch);
    }
    expect(Array.from(TLS_EDGE_SPACE).sort()).to.deep.equal(trimmed.sort());
    for (const ch of TLS_EDGE_SPACE) {
      const hex = ch.charCodeAt(0).toString(16);
      expect(
        tlsState(`${ch}postgresql://db.example/x?sslmode=require`),
        hex,
      ).to.equal('unknown');
      expect(
        tlsState(`postgresql://db.example/x?sslmode=require${ch}`),
        hex,
      ).to.equal('unknown');
    }
  });

  it('keeps an encoded password apart from the host', () => {
    expect(
      tlsState('postgresql://app:p%40ss@db.example/x?sslmode=require'),
    ).to.equal('tls');
  });

  // node-pg's own Client is the oracle: a quiet answer must be what it does; a URL it refuses never connects
  it('gives a quiet answer only when node-pg itself agrees', () => {
    const local = ['', 'localhost', '127.0.0.1', '::1'];
    fc.assert(
      fc.property(
        fc.constantFrom('postgresql', 'postgres', 'POSTGRESQL', 'PostgreSQL'),
        fc.constantFrom('', 'app@', 'app:pw@', 'app:p%40w@'),
        fc.constantFrom(
          '',
          'localhost',
          '127.0.0.1',
          '[::1]',
          'db.example',
          'db.example:5432',
          'db%2Eexample',
          '%2Ftmp',
          'x@db.example',
        ),
        fc.array(
          fc.constantFrom(
            'sslmode=disable',
            'sslmode=prefer',
            'sslmode=require',
            'host=db.example',
            'host=localhost',
            'host=/tmp',
            'service=remote',
            '%73slmode=disable',
            'sslmode=%64isable',
            'ssl=true',
            'user=app',
            'sslrootcert=system',
          ),
          { maxLength: 3 },
        ),
        fc.constantFrom('', '#f', '#f?sslmode=require', '#?sslmode=disable'),
        fc.option(fc.constantFrom('disable', 'prefer', 'require')),
        fc.option(fc.constantFrom('db.example', 'localhost')),
        // a control character at any place, or whitespace at both ends, in about half the URLs
        fc.constantFrom('', '', '', '\t', '\n', '\r', '\x00', '\x7f', '\x85'),
        fc.nat(120),
        fc.constantFrom(
          '',
          '',
          '',
          '',
          ' ',
          '\ufeff',
          '\u3000',
          '\u00a0',
          '\u2028',
        ),
        (
          scheme,
          user,
          host,
          params,
          fragment,
          sslmode,
          pghost,
          control,
          at,
          edge,
        ) => {
          const clean = `${scheme}://${user}${host}/x${params.length ? `?${params.join('&')}` : ''}${fragment}`;
          const cut = at % (clean.length + 1);
          const u = `${edge}${clean.slice(0, cut)}${control}${clean.slice(cut)}${edge}`;
          clearTlsEnv();
          if (sslmode !== null) process.env.PGSSLMODE = sslmode;
          if (pghost !== null) process.env.PGHOST = pghost;
          const got = tlsState(u);
          if (control !== '' || edge !== '') {
            expect(got, JSON.stringify(u)).to.equal('unknown');
            return;
          }
          // node-pg opens a file named "system": never a quiet answer
          if (clean.includes('sslrootcert=system')) {
            expect(['system_ca', 'unknown'], u).to.include(got);
            return;
          }
          let client: Client;
          try {
            client = new Client({ connectionString: u });
          } catch {
            return;
          }
          expect(got, u).to.not.equal(undefined);
          const isLocal =
            client.host.startsWith('/') ||
            local.includes(client.host.toLowerCase());
          if (got === 'local') expect(isLocal, u).to.equal(true);
          if (got === 'tls') expect(client.ssl, u).to.be.ok;
          if (got === 'disabled') expect(client.ssl, u).to.not.be.ok;
        },
      ),
      propertyRuns(500),
    );
  });

  const cases: [string, string][] = [
    [url('db.example.com:5432/x'), 'plaintext'],
    [url('db.example.com/x?sslmode=disable'), 'disabled'],
    // node-pg requires TLS for prefer and allow; it never falls back to plaintext
    [url('db.example.com/x?sslmode=prefer'), 'tls'],
    [url('db.example.com/x?sslmode=allow'), 'tls'],
    [url('db.example.com/x?sslmode=require'), 'tls'],
    [url('db.example.com/x?sslmode=verify-full'), 'tls'],
    [url('db.example.com/x?ssl=true'), 'tls'],
    [url('localhost/x'), 'local'],
    [url('127.0.0.1/x'), 'local'],
    [url('[::1]/x'), 'local'],
    [url('db.example.com/x?host=/var/run/postgresql'), 'local'],
  ];
  for (const [u, want] of cases) {
    it(`${u.replace(secret, '***')} is ${want}`, () => {
      expect(tlsState(u)).to.equal(want);
    });
  }

  it('reads PGSSLMODE when the URL has no sslmode', () => {
    process.env.PGSSLMODE = 'require';
    expect(tlsState(url('db.example.com/x'))).to.equal('tls');
    process.env.PGSSLMODE = 'disable';
    expect(tlsState(url('db.example.com/x'))).to.equal('disabled');
  });

  it('is undefined for what is not a URL', () => {
    expect(tlsState('not a url')).to.equal(undefined);
  });

  // node-pg reads sslrootcert as a file path: "system" fails at connect, whatever sslmode says
  for (const q of [
    'sslrootcert=system',
    'sslmode=verify-full&sslrootcert=system',
    'sslrootcert=system&sslmode=require',
    'sslmode=disable&sslrootcert=system',
    'sslrootcert=%73ystem&sslmode=verify-full',
  ]) {
    it(`is system_ca, never tls, for ?${q}`, () => {
      expect(tlsState(url(`db.example.com/x?${q}`))).to.equal('system_ca');
    });
  }

  it('is system_ca for a local host too', () => {
    expect(
      tlsState(url('localhost/x?sslmode=verify-full&sslrootcert=system')),
    ).to.equal('system_ca');
  });
});

describe('plaintextRemoteWarning', () => {
  const env = envGuard();
  beforeEach(() => {
    env.snapshot();
    clearTlsEnv();
  });
  afterEach(() => env.restore());

  it('keeps PGSSLMODE from reaching the next case', () => {
    process.env.PGSSLMODE = 'disable';
    expect(plaintextRemoteWarning('x', url('db.example.com/x'))).to.equal(
      undefined,
    );
  });

  it('says to name a CA file, as Python does', () => {
    expect(
      plaintextRemoteWarning('service "node"', url('db.example.com/x')),
    ).to.equal(
      `PostgreSQL URL of service "node" may connect to a non-local PostgreSQL server without TLS; a later release will refuse it. Set sslmode=verify-full and sslrootcert=<CA file> in the URL's query, once each (for a public CA, the image's bundle /etc/ssl/certs/ca-certificates.crt), or sslmode=disable to keep this connection in plaintext on a private network; or set PG_ALLOW_PLAINTEXT=1 for every connection`,
    );
  });

  it('names the label, never the URL', () => {
    const w = plaintextRemoteWarning('service "node"', url('db.example.com/x'));
    expect(w).to.include('service "node"').and.include('without TLS');
    expect(w).to.not.include(secret);
    expect(w).to.not.include('db.example.com');
  });

  it('is silent for an explicit sslmode=disable, which is an opt-out', () => {
    expect(
      plaintextRemoteWarning('x', url('db.example.com/x?sslmode=disable')),
    ).to.equal(undefined);
  });
});

describe('createPgPool TLS note', () => {
  const env = envGuard();
  let warn: sinon.SinonStub;
  let info: sinon.SinonStub;
  beforeEach(() => {
    env.snapshot();
    clearTlsEnv();
    warn = sinon.stub(Logger.prototype, 'warn');
    info = sinon.stub(Logger.prototype, 'info');
  });
  afterEach(() => {
    sinon.restore();
    env.restore();
  });

  // Service names are unique per test: the once-per-process memory is not reset between tests.
  const open = (service: string, rest: string) =>
    createPgPool({ connectionString: url(rest), service, version: 't' }).end();

  const tlsWarnings = () =>
    warn.getCalls().filter((c) => String(c.args[0]).includes('without TLS'));
  const tlsInfos = () =>
    info.getCalls().filter((c) => String(c.args[0]).includes('without TLS'));

  for (const host of ['pgbouncer', '10.0.0.5', 'db.example.com']) {
    it(`warns for no sslmode on ${host}`, async () => {
      await open(`implicit-${host}`, `${host}:5432/x`);
      expect(tlsWarnings()).to.have.length(1);
    });
  }

  it('warns once per process for the same service and URL', async () => {
    for (let i = 0; i < 5; i++) await open('once-same', 'pgbouncer:6432/x');
    expect(tlsWarnings()).to.have.length(1);
  });

  it('still warns for another service or host', async () => {
    await open('once-a', 'pgbouncer/x');
    await open('once-a', 'pgbouncer/x');
    await open('once-b', 'pgbouncer/x');
    await open('once-a', 'db.example.com/x');
    expect(tlsWarnings()).to.have.length(3);
  });

  it('warns once per effective host', async () => {
    for (const h of [
      'remote-a.example',
      'remote-b.example',
      'remote-a.example',
    ])
      await open('per-host', `localhost/x?host=${h}`);
    expect(tlsWarnings()).to.have.length(2);
  });

  it('warns when it cannot tell whether a URL uses TLS', async () => {
    notePlaintext('service "unknown-url"', 'postgresql://[bad/x');
    const w = warn
      .getCalls()
      .map((c) => String(c.args[0]))
      .filter((m) =>
        m.includes('cannot tell whether this connection uses TLS'),
      );
    expect(w).to.deep.equal([
      'PostgreSQL URL of service "unknown-url": cannot tell whether this connection uses TLS; give the URL a plain host with no service and a single sslmode=require (or sslmode=disable for an in-network server), or set PG_ALLOW_PLAINTEXT=1 to accept the connection as it is',
    ]);
  });

  it('warns about sslrootcert=system, also with PG_ALLOW_PLAINTEXT=1', async () => {
    process.env.PG_ALLOW_PLAINTEXT = '1';
    await open(
      'system-ca',
      'db.example.com/x?sslmode=verify-full&sslrootcert=system',
    ).catch(() => undefined);
    const w = warn
      .getCalls()
      .map((c) => String(c.args[0]))
      .filter((m) => m.includes('sslrootcert=system'));
    expect(w).to.deep.equal([
      `PostgreSQL URL of service "system-ca": sslrootcert=system is read only by libpq; asyncpg and node-pg read it as a file named system and cannot verify the server. Set sslrootcert to a CA file path (for a public CA, the image's bundle /etc/ssl/certs/ca-certificates.crt)`,
    ]);
  });

  it('logs sslmode=disable once at info, never as a warning', async () => {
    await open('opt-out', 'pgbouncer/x?sslmode=disable');
    await open('opt-out', 'pgbouncer/x?sslmode=disable');
    expect(tlsWarnings()).to.have.length(0);
    expect(tlsInfos()).to.have.length(1);
  });

  it('is silent for localhost, a socket host or TLS', async () => {
    await open('silent', 'localhost/x');
    await open('silent', 'db.example.com/x?host=/var/run/postgresql');
    await open('silent', 'db.example.com/x?sslmode=require');
    await open('silent', 'db.example.com/x?sslmode=prefer');
    expect(tlsWarnings()).to.have.length(0);
    expect(tlsInfos()).to.have.length(0);
  });

  it('checks the migrate pool of the document-store move', async () => {
    await createMigratePool(url('db.example.com/migrate-pool')).end();
    expect(tlsWarnings().map((c) => String(c.args[0]))).to.have.length(1);
    expect(String(tlsWarnings()[0]!.args[0])).to.include('PG_MIGRATE_URL');
  });

  it('PG_ALLOW_PLAINTEXT=1 turns every warning into one info line', async () => {
    process.env.PG_ALLOW_PLAINTEXT = '1';
    await open('allowed-a', 'pgbouncer/x');
    await open('allowed-b', 'db.example.com/x');
    expect(tlsWarnings()).to.have.length(0);
    expect(
      info
        .getCalls()
        .filter((c) => String(c.args[0]).includes('PG_ALLOW_PLAINTEXT')),
    ).to.have.length(1);
  });
});
