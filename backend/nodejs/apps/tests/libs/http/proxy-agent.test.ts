import { expect } from 'chai';
import { execFile } from 'child_process';
import http from 'http';
import type { AddressInfo } from 'net';
import { promisify } from 'util';
import {
  assertNativeProxySupport,
  envProxyAgentOptions,
} from '../../../src/libs/http/proxy-agent';
import { TelemetryService } from '../../../src/plugins/telemetry-push/telemetry.service';

const run = promisify(execFile);
const ENV = [
  'NODE_USE_ENV_PROXY',
  'HTTP_PROXY',
  'HTTPS_PROXY',
  'NO_PROXY',
  'PIPESHUB_HTTP_PROXY',
];

describe('outbound calls behind a forward proxy', () => {
  const seen: string[] = [];
  const saved = new Map<string, string | undefined>();
  let proxy: http.Server;
  let url: string;

  before((done) => {
    proxy = http.createServer((req, res) => {
      seen.push(`${req.method} ${req.url}`);
      res.end('ok');
    });
    proxy.on('connect', (req, socket) => {
      seen.push(`CONNECT ${req.url}`);
      socket.end('HTTP/1.1 403 Forbidden\r\n\r\n');
    });
    proxy.listen(0, '127.0.0.1', () => {
      url = `http://127.0.0.1:${(proxy.address() as AddressInfo).port}`;
      done();
    });
  });
  after(() => {
    proxy.closeAllConnections();
    proxy.close();
  });
  beforeEach(() => {
    seen.length = 0;
    for (const name of ENV) {
      saved.set(name, process.env[name]);
      delete process.env[name];
    }
  });
  afterEach(() => {
    for (const [name, value] of saved) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });

  // Requests run in their own process: a test file loaded earlier can leave
  // `http.request` replaced (nock), and Node reads NODE_USE_ENV_PROXY at start-up.
  const child = async (
    script: string,
    env: NodeJS.ProcessEnv,
  ): Promise<string> => {
    const { stdout } = await run(
      process.execPath,
      [
        '-r',
        'ts-node/register',
        '-r',
        './tests/helpers/offline-child.ts',
        '-e',
        script,
      ],
      {
        env: {
          PATH: process.env.PATH,
          TS_NODE_PROJECT: 'tsconfig.test.json',
          TS_NODE_TRANSPILE_ONLY: 'true',
          NODE_USE_ENV_PROXY: '1',
          PIPESHUB_HTTP_PROXY: url,
          HTTP_PROXY: url,
          ...env,
        },
        timeout: 110000,
      },
    );
    return stdout;
  };

  // GETs each target with an agent of its own, as the SDK clients do.
  const viaAgent = (targets: string[]): string => `
    const http = require('http');
    const { envProxyAgentOptions } = require('./src/libs/http/proxy-agent');
    const agent = new http.Agent(envProxyAgentOptions());
    const get = (target) => new Promise((resolve) => {
      http.get(target, { agent }, (res) => {
        let body = '';
        res.on('data', (chunk) => (body += chunk));
        res.on('end', () => resolve(body));
      }).on('error', () => resolve('error'));
    });
    (async () => {
      const answers = [];
      for (const target of ${JSON.stringify(targets)}) answers.push(await get(target));
      console.log(JSON.stringify(answers));
      process.exit(0);
    })();
  `;

  it('adds nothing to an agent without a PIPESHUB_* proxy, standard variables or not', () => {
    expect(
      envProxyAgentOptions({ HTTP_PROXY: 'http://proxy:3128' }),
    ).to.deep.equal({});
    expect(
      envProxyAgentOptions({
        NODE_USE_ENV_PROXY: '1',
        HTTP_PROXY: 'http://proxy:3128',
      }),
    ).to.deep.equal({});
  });

  it('keeps the child processes off the network', async function () {
    this.timeout(120000);
    const stdout = await child(
      `
        const net = require('net');
        const dns = require('dns');
        const dial = new Promise((resolve) => {
          net.connect(9, '192.0.2.1').on('error', (e) => resolve(e.message));
        });
        const name = new Promise((resolve) => {
          dns.lookup('api.external.test', (e) => resolve(e && e.message));
        });
        Promise.all([dial, name]).then((answers) => {
          console.log(JSON.stringify(answers));
          process.exit(0);
        });
      `,
      {},
    );
    expect(JSON.parse(stdout)).to.deep.equal([
      'unit tests do not reach the network: 192.0.2.1:9',
      'getaddrinfo ENOTFOUND api.external.test',
    ]);
  });

  it('sends a custom agent through the proxy, except NO_PROXY suffixes', async function () {
    this.timeout(120000);
    const stdout = await child(
      viaAgent(['http://api.external.test/out', 'http://wiki.corp.test/in']),
      { NO_PROXY: '.corp.test' },
    );
    expect(JSON.parse(stdout)).to.deep.equal(['ok', 'error']);
    expect(seen).to.deep.equal(['GET http://api.external.test/out']);
  });

  it('treats NO_PROXY=* as no proxy', async function () {
    this.timeout(120000);
    const stdout = await child(viaAgent(['http://api.external.invalid/out']), {
      NO_PROXY: '*',
    });
    expect(JSON.parse(stdout)).to.deep.equal(['error']);
    expect(seen).to.deep.equal([]);
  });

  it('gives an agent the proxy variables and nothing else', () => {
    const options = envProxyAgentOptions({
      NODE_USE_ENV_PROXY: '1',
      PIPESHUB_HTTPS_PROXY: 'http://proxy:3128',
      https_proxy: 'http://proxy:3128',
      NO_PROXY: 'a.test',
      SECRET_KEY: 'not-for-an-agent',
    });
    expect(options.proxyEnv).to.deep.equal({
      https_proxy: 'http://proxy:3128',
      NO_PROXY: 'a.test',
    });
  });

  it('refuses a managed proxy on a Node without agent proxy support', () => {
    const env = { NODE_USE_ENV_PROXY: '1', PIPESHUB_HTTPS_PROXY: 'http://u:secret@proxy:3128' };
    for (const version of ['22.0.0', '22.20.0', '23.11.0', '24.4.1']) {
      expect(() => assertNativeProxySupport(env, version, '1'), version).to.throw(
        version,
      );
      expect(() => assertNativeProxySupport(env, version, '1'), version).not.to.throw(
        /secret/,
      );
    }
    for (const version of ['22.21.0', '22.24.0', '24.5.0', '25.0.0', '26.13.0']) {
      expect(() => assertNativeProxySupport(env, version, '1'), version).not.to.throw();
    }
    // Without a PIPESHUB_* proxy nothing depends on the support.
    expect(() =>
      assertNativeProxySupport({ NODE_USE_ENV_PROXY: '1', HTTPS_PROXY: 'http://proxy:3128' }, '22.0.0', '1'),
    ).not.to.throw();
  });

  it('refuses a managed proxy that Node was not told to use', () => {
    const env = { NODE_USE_ENV_PROXY: '1', PIPESHUB_HTTPS_PROXY: 'http://u:secret@proxy:3128' };
    for (const atStart of ['', '0']) {
      const check = () => assertNativeProxySupport(env, '24.14.0', atStart);
      expect(check).to.throw('NODE_USE_ENV_PROXY=1');
      expect(check).not.to.throw(/secret/);
    }
    expect(() => assertNativeProxySupport({ HTTPS_PROXY: 'http://proxy:3128' }, '24.14.0', '')).not.to.throw();
  });

  it('counts a PIPESHUB_* proxy of only spaces as unset, as the Python settings do', () => {
    const env = { PIPESHUB_HTTP_PROXY: '  ', PIPESHUB_HTTPS_PROXY: '\t', HTTPS_PROXY: 'http://proxy:3128' };
    expect(envProxyAgentOptions({ ...env, NODE_USE_ENV_PROXY: '1' })).to.deep.equal({});
    expect(() => assertNativeProxySupport(env, '22.0.0', '')).not.to.throw();
  });

  for (const entry of ['src/index', 'src/integrations/slack-bot/src/index']) {
    it(`stops ${entry} when only .env sets NODE_USE_ENV_PROXY`, async function () {
      this.timeout(120000);
      const stderr = await child(
        `
          const fs = require('fs');
          const path = require('path');
          const root = process.cwd();
          const dir = fs.mkdtempSync(path.join(require('os').tmpdir(), 'env-late-'));
          fs.writeFileSync(path.join(dir, '.env'), 'NODE_USE_ENV_PROXY=1\\n');
          process.chdir(dir);
          process.on('exit', () => fs.rmSync(dir, { recursive: true, force: true }));
          require(path.join(root, '${entry}'));
          setTimeout(() => process.exit(0), 2000);
        `,
        { NODE_USE_ENV_PROXY: undefined },
      ).then(
        () => '',
        (error: { stderr: string }) => error.stderr,
      );
      expect(stderr).to.contain('need NODE_USE_ENV_PROXY=1');
    });
  }

  it('stops the API at start on such a Node', async function () {
    this.timeout(120000);
    const stderr = await child(
      `
        Object.defineProperty(process.versions, 'node', { value: '22.20.0' });
        require('./src/index');
      `,
      {},
    ).then(
      () => '',
      (error: { stderr: string }) => error.stderr,
    );
    expect(stderr).to.contain('PIPESHUB_HTTP_PROXY').and.to.contain('22.20.0');
  });

  it('sends the S3 client through the proxy', async function () {
    this.timeout(120000);
    await child(
      `
        const { createS3Service } = require('./src/modules/storage/providers/s3-client');
        const s3 = createS3Service({
          region: 'us-east-1', accessKeyId: 'test', secretAccessKey: 'test', forcePathStyle: true,
        });
        s3.headObject({ Bucket: 'bucket', Key: 'key' }).promise().then(() => process.exit(0));
      `,
      { PIPESHUB_STORAGE_S3_ENDPOINT: 'http://s3.external.test' },
    );
    expect(seen).to.deep.equal(['HEAD http://s3.external.test/bucket/key']);
  });

  it('gives the telemetry agent the proxy', () => {
    process.env.NODE_USE_ENV_PROXY = '1';
    process.env.PIPESHUB_HTTP_PROXY = url;
    process.env.HTTP_PROXY = url;
    const service = Object.create(TelemetryService.prototype) as {
      createHttpsAgent(): { options: { proxyEnv?: NodeJS.ProcessEnv } };
    };
    expect(service.createHttpsAgent().options.proxyEnv?.HTTP_PROXY).to.equal(
      url,
    );
  });

  it('honours NODE_USE_ENV_PROXY for fetch and axios, but never for client metadata documents', async function () {
    this.timeout(120000);
    // Node reads NODE_USE_ENV_PROXY at start-up, so this needs its own process.
    const script = `
      require('reflect-metadata');
      const axios = require('axios');
      const { fetchClientMetadataDocument } = require('./src/modules/oauth_provider/services/client_metadata_document');
      const quiet = () => {};
      (async () => {
        await fetch('http://fetch.external.test/').then((r) => r.text()).catch(quiet);
        await axios.get('http://axios.external.test/', { timeout: 5000 }).catch(quiet);
        await fetch('http://store.corp.test/').catch(quiet);
        const cimd = await fetchClientMetadataDocument('https://client.external.test/meta.json').catch((e) => e.message);
        const literal = await fetchClientMetadataDocument('https://169.254.169.254/meta.json').catch((e) => e.message);
        console.log(JSON.stringify([cimd, literal]));
        process.exit(0);
      })();
    `;
    const stdout = await child(script, {
      HTTPS_PROXY: url,
      NO_PROXY: '.corp.test',
    });
    expect(seen).to.have.length(2);
    // For a plain-http URL, fetch asks for a tunnel on some Node releases and
    // forwards the request on others; either way it went to the proxy.
    expect(seen[0]).to.be.oneOf([
      'CONNECT fetch.external.test:80',
      'GET http://fetch.external.test/',
    ]);
    expect(seen[1]).to.equal('GET http://axios.external.test/');
    // Refused by its own DNS lookup, not by the proxy.
    expect(stdout).to.contain('ENOTFOUND');
    expect(stdout).to.contain('non-public');
  });
});
