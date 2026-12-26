import rehypeKatex from 'rehype-katex';
import type { Element, ElementContent, Root } from 'hast';

/** Drawn formulas kept: many more than the block being written has. */
const KEPT = 200;
const drawn = new Map<string, ElementContent[]>();

const draw = rehypeKatex() as (tree: Root, file: Parameters<ReturnType<typeof rehypeKatex>>[1]) => void;

const classesOf = (node: Element): unknown[] => (Array.isArray(node.properties.className) ? node.properties.className : []);
const isFormula = (node: Element): boolean =>
  classesOf(node).some((name) => name === 'language-math' || name === 'math-inline' || name === 'math-display') ||
  (node.tagName === 'pre' && node.children.some((child) => child.type === 'element' && classesOf(child).includes('language-math')));
const textOf = (node: ElementContent): string => (node.type === 'text' ? node.value : node.type === 'element' ? node.children.map(textOf).join('') : '');
const kindOf = (node: ElementContent): string => (node.type === 'element' ? `${node.tagName}.${classesOf(node).join('.')}>${node.children.map(kindOf).join('')}` : '');

/**
 * `rehypeKatex`, once for each formula. While an answer is written every word draws its last block anew, and one formula
 * there costs more than all the words around it: a formula that has not changed is taken as it was drawn.
 */
export function rehypeFormulas() {
  return (tree: Root, file: Parameters<typeof draw>[1]) => {
    const go = (parent: Root | Element) => {
      parent.children = (parent.children as ElementContent[]).flatMap((node) => {
        if (node.type !== 'element') return [node];
        if (!isFormula(node)) {
          go(node);
          return [node];
        }
        const key = `${kindOf(node)}\0${textOf(node)}`;
        let formula = drawn.get(key);
        if (!formula) {
          const alone: Root = { type: 'root', children: [node] };
          draw(alone, file);
          formula = alone.children as ElementContent[];
          if (drawn.size >= KEPT) drawn.delete(drawn.keys().next().value as string);
          drawn.set(key, formula);
        }
        return formula;
      });
    };
    go(tree);
  };
}
