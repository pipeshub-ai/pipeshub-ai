import { EncryptionService } from '../encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../../modules/configuration_manager/config/config';
import { Cipher } from './updateConfig';

/** The cipher the stored configuration is written with (the process's SECRET_KEY). */
export const configCipher = (): Cipher => {
  const config = loadConfigurationManagerConfig();
  return EncryptionService.getInstance(config.algorithm, config.secretKey);
};
