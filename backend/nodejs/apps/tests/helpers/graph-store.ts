/** The graph store the install names, for the tests of the calling `describe`; unset, it is ArangoDB. */
export const onGraphStore = (name: string): void => {
  let before: string | undefined;
  beforeEach(() => {
    before = process.env.DATA_STORE;
    process.env.DATA_STORE = name;
  });
  afterEach(() => {
    if (before === undefined) delete process.env.DATA_STORE;
    else process.env.DATA_STORE = before;
  });
};
