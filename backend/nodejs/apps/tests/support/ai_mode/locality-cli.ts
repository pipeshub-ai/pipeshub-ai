// Node's model-endpoint classifier, driven from pytest: the same inputs go through both languages' classifiers.
// Reads a JSON list of endpoint strings on stdin, writes the list of verdicts (true = local) on stdout.
import { readFileSync } from 'fs';
import { isLocalEndpoint } from '../../../src/modules/ai_mode/locality';

const inputs = JSON.parse(readFileSync(0, 'utf8')) as unknown[];
process.stdout.write(JSON.stringify(inputs.map((input) => isLocalEndpoint(input))));
