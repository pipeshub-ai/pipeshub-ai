// Credential-named log fields in every spelling: snake, kebab, camel, upper case, an acronym glued to the credential word.
// Each case goes through the real Logger (sanitizeForLogging, then the winston redaction format)
// and, separately, through redactLogMetadata alone (the format every winston line passes).
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Logger } from '../../../src/libs/services/logger.service';
import { redactLogMetadata } from '../../../src/libs/utils/log-redaction.utils';

const CASES: Record<string, unknown> = {
  CONNECTION_STRING: 'postgres://u:FAKE-01@h/db',
  ConnectionString: 'FAKE-02',
  'connection-string': 'FAKE-03',
  dbConnectionString: 'FAKE-04',
  PASSPHRASE: 'FAKE-05',
  sshKeyPassphrase: 'FAKE-06',
  serviceAccountJSON: '{"x":"FAKE-07"}',
  SERVICE_ACCOUNT_JSON: '{"x":"FAKE-08"}',
  gcpServiceAccountJson: '{"x":"FAKE-09"}',
  'service-account-json': '{"x":"FAKE-10"}',
  serviceAccountKey: 'FAKE-11',
  nested: { deeper: { connectionString: 'FAKE-12' } },
  list: [{ passphrase: 'FAKE-13' }, { serviceAccountJson: 'FAKE-14' }],
  connectionStringObject: { connectionString: { host: 'h', user: 'u', pw: 'FAKE-15' } },
  a: { b: { c: { d: { e: { f: { connectionString: 'FAKE-16' } } } } } },
  // Acronym glued to the credential word: the key splitter only breaks lower→Upper.
  DBPassword: 'FAKE-17',
  AWSAccessKey: 'FAKE-18',
  AWSSecretKey: 'FAKE-19',
  SMTPPassphrase: 'FAKE-20',
  GCPServiceAccountJSON: '{"x":"FAKE-21"}',
  MongoDBConnectionString: 'FAKE-22',
};

const KEEP = { tokenCount: 3, model: 'visible-model', apiKeyCount: 2 };

// Which case each marker belongs to (the `list` entry carries two markers).
const MARKER_OWNER: Record<string, string> = {};
for (const [key, value] of Object.entries(CASES)) {
  for (const m of JSON.stringify(value).match(/FAKE-\d\d/g) ?? []) MARKER_OWNER[m] = key;
}
const leaks = (rendered: string): string[] =>
  [...new Set(rendered.match(/FAKE-\d\d/g) ?? [])].sort().map((m) => `${MARKER_OWNER[m]} (${m})`);

describe('Logger: credential-named metadata fields', () => {
  let processLogger: Logger | undefined;
  const cleanups: Array<() => void> = [];
  before(() => {
    processLogger = (Logger as any).instance;
  });
  after(() => {
    (Logger as any).instance = processLogger;
  });
  afterEach(() => {
    sinon.restore();
    for (const undo of cleanups.splice(0)) undo();
  });

  it('the full Logger path writes none of them', () => {
    const logger = new Logger({ service: 'credential-field-names' });
    const winstonLogger = (logger as any).logger;
    // Another test in the same worker may have raised the shared level.
    const priorLevel = winstonLogger.level;
    winstonLogger.level = 'info';
    cleanups.push(() => {
      winstonLogger.level = priorLevel;
    });
    const captured: any[] = [];
    sinon.stub(winstonLogger, 'log').callsFake((info: any) => {
      captured.push(info);
      return winstonLogger;
    });
    logger.info('credential-field-names', { ...CASES, ...KEEP });
    expect(captured).to.have.length(1);
    const info = winstonLogger.format.transform({ ...captured[0] }, {});
    const rendered = String(info[Symbol.for('message')]) + JSON.stringify(info.metadata ?? info);
    expect(leaks(rendered), 'keys written in clear').to.deep.equal([]);
    expect(rendered).to.contain('visible-model');
  });

  it('redactLogMetadata alone writes none of them', () => {
    const rendered = JSON.stringify(redactLogMetadata({ ...CASES, ...KEEP }));
    expect(leaks(rendered), 'keys written in clear').to.deep.equal([]);
    expect(rendered).to.contain('visible-model');
  });
});
