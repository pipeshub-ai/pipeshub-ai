import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { ApiDocsService } from '../../../src/modules/api-docs/docs.service';

describe('API docs: what a change to mail or to the sign-in methods can answer', () => {
  const logger: any = { info: sinon.stub(), warn: sinon.stub(), error: sinon.stub(), debug: sinon.stub() };
  let paths: any;

  before(async () => {
    const service = new ApiDocsService(logger);
    await service.initialize();
    paths = service.getCombinedSpec().paths;
  });

  for (const [method, path] of [
    ['post', '/configurationManager/smtpConfig'],
    ['delete', '/configurationManager/smtpConfig'],
    ['put', '/configurationManager/smtpConfig/enabled'],
  ] as const) {
    it(`${method.toUpperCase()} ${path} lists the 503 and a 504 saying the change is stored`, () => {
      const { responses } = paths[path][method];
      expect(responses).to.have.property('503');
      expect(responses['504']?.description).to.contain('The change is stored');
    });
  }

  it('POST /orgAuthConfig/updateAuthMethod lists the 503', () => {
    expect(paths['/orgAuthConfig/updateAuthMethod'].post.responses['503']?.description).to.contain('Nothing is stored');
  });
});
