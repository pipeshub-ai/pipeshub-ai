/**
 * The item pin repository on MongoDB.
 *
 *   MONGO_IT_URI=mongodb://localhost:27017 npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --no-config \
 *     --require reflect-metadata --require ts-node/register --extension ts --exit tests/modules/pins/pin-store.mongo.itest.ts
 */
import 'reflect-metadata';
import { describeMongoItemPins } from '../../stores/mongo-item-pin-suite';

describeMongoItemPins();
