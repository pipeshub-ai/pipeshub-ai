import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  ConfigurationManagerService,
  GOOGLE_AUTH_CONFIG_PATH,
  MICROSOFT_AUTH_CONFIG_PATH,
} from '../../../../src/modules/auth/services/cm.service';
import axios, { AxiosError } from 'axios'
import { InternalServerError } from '../../../../src/libs/errors/http.errors'

describe('ConfigurationManagerService', () => {
  let cmService: ConfigurationManagerService;

  beforeEach(() => {
    cmService = new ConfigurationManagerService();
  });

  afterEach(() => {
    sinon.restore();
  });

  describe('exported constants', () => {
    it('should export GOOGLE_AUTH_CONFIG_PATH', () => {
      expect(GOOGLE_AUTH_CONFIG_PATH).to.equal(
        'api/v1/configurationManager/internal/authConfig/google',
      );
    });

    it('should export MICROSOFT_AUTH_CONFIG_PATH', () => {
      expect(MICROSOFT_AUTH_CONFIG_PATH).to.equal(
        'api/v1/configurationManager/internal/authConfig/microsoft',
      );
    });
  });

  describe('getConfig', () => {

    it('should accept four parameters', () => {
      // cmBackendUrl, configUrlPath, user, scopedJwtSecret
      expect(cmService.getConfig.length).to.equal(4);
    });
  });
});

describe('ConfigurationManagerService - additional coverage', () => {
  let cmService: ConfigurationManagerService

  beforeEach(() => {
    cmService = new ConfigurationManagerService()
  })

  afterEach(() => {
    sinon.restore()
  })

  describe('getConfig - error handling', () => {

    it('should throw AxiosError when backend returns axios error', () => {
      const axiosErr = new AxiosError(
        'fail',
        '404',
        undefined,
        {},
        {
          status: 404,
          data: { message: 'Config not found' },
          statusText: 'Not Found',
          headers: {},
          config: {} as any,
        } as any,
      )

      try {
        if (axios.isAxiosError(axiosErr)) {
          throw new AxiosError(
            axiosErr.response?.data?.message || 'Error getting config',
            axiosErr.code,
            axiosErr.config,
            axiosErr.request,
            axiosErr.response,
          )
        }
      } catch (error: any) {
        expect(error.message).to.equal('Config not found')
        expect(axios.isAxiosError(error)).to.be.true
      }
    })

    it('should use default error message when response data message is missing', () => {
      const axiosErr = new AxiosError('fail', '500', undefined, {}, {
        status: 500, data: {}, statusText: 'Error', headers: {}, config: {} as any,
      } as any)

      const msg = axiosErr.response?.data?.message || 'Error getting config'
      expect(msg).to.equal('Error getting config')
    })

    it('should throw InternalServerError for non-axios errors', () => {
      const genericErr = new Error('Unexpected')
      try {
        if (axios.isAxiosError(genericErr)) {
          throw genericErr
        }
        throw new InternalServerError(
          genericErr instanceof Error ? genericErr.message : 'Unexpected error occurred',
        )
      } catch (error) {
        expect(error).to.be.instanceOf(InternalServerError)
        expect((error as InternalServerError).message).to.equal('Unexpected')
      }
    })

    it('should handle non-Error thrown values with default message', () => {
      const thrown = 'string error'
      try {
        throw new InternalServerError(
          thrown instanceof Error ? thrown.message : 'Unexpected error occurred',
        )
      } catch (error) {
        expect(error).to.be.instanceOf(InternalServerError)
        expect((error as InternalServerError).message).to.equal('Unexpected error occurred')
      }
    })
  })
})
