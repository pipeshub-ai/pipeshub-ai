import { expect } from 'chai';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';

/**
 * MEM-V2-CIT-1a (QA r2 N3): the citation rules run in Mongoose middleware (citation.schema.ts). Two write forms skip it:
 * `Model.bulkSave` (no validate hook) and `save({ validateBeforeSave: false })`. No source file that uses the citation
 * model may call either; a new writer that needs one must add the rule to it first.
 */
const SRC = join(__dirname, '../../../../src');
const CITATION_MODEL = /enterprise_search\/schema\/citation\.schema['"]/;
const SKIPPING_FORMS = [/\.bulkSave\s*\(/, /validateBeforeSave\s*:\s*false/];

const sources = (dir: string): string[] =>
  readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sources(path);
    return /\.ts$/.test(name) ? [path] : [];
  });

/** The forms that skip the rules, in a file that reaches the citation model. */
export function skippingForms(text: string): string[] {
  if (!CITATION_MODEL.test(text)) return [];
  return SKIPPING_FORMS.filter((form) => form.test(text)).map(String);
}

describe('citation model write forms (MEM-V2-CIT-1a)', () => {
  it('no source file that uses the citation model writes with bulkSave or save without validation', () => {
    const offenders = sources(SRC)
      .map((file) => [relative(SRC, file), skippingForms(readFileSync(file, 'utf8'))] as const)
      .filter(([, forms]) => forms.length > 0);
    expect(offenders).to.deep.equal([]);
  });

  it('catches each form (negative controls)', () => {
    const imports = "import Citation from '../../modules/enterprise_search/schema/citation.schema';\n";
    expect(skippingForms(`${imports}await Citation.bulkSave(docs);`)).to.have.length(1);
    expect(skippingForms(`${imports}await doc.save({ validateBeforeSave: false });`)).to.have.length(1);
    expect(skippingForms('await Other.bulkSave(docs);')).to.deep.equal([]);
  });
});
