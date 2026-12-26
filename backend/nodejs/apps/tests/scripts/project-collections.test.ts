import { expect } from 'chai'
import { getCurrentOrgId } from '../../src/libs/context/orgContext'
import { setOrgRepository } from '../../src/libs/repositories/org'
import { setProjectRepository } from '../../src/libs/repositories/project'
import { main, projectCollections, USAGE } from '../../src/scripts/project-collections'

const ORG = '65a000000000000000000001'

describe('scripts/project-collections', () => {
  const live = (found: boolean) =>
    setOrgRepository({ getLive: async (id: string) => (found && id === ORG ? { _id: ORG } : null) } as never)

  afterEach(() => {
    setOrgRepository()
    setProjectRepository()
  })

  it('names each linked collection of the organization with ids and roles only, asked for as that organization', async () => {
    live(true)
    const asked: unknown[] = []
    setProjectRepository({
      listWithLinkedKb: async (...args: unknown[]) => {
        asked.push([...args, getCurrentOrgId()])
        return [
          {
            _id: 'p1',
            userId: 'u1',
            name: 'Plans',
            linkedKnowledgeBaseId: 'kb1',
            members: [{ principalType: 'user', principalId: 'u2', role: 'editor', addedBy: 'u1' }],
          },
        ]
      },
    } as never)
    const before = Date.now()

    const { at, ...rest } = await projectCollections(ORG)

    expect(rest).to.deep.equal({
      org: ORG,
      projects: [{ collection: 'kb1', owner: 'u1', members: [{ type: 'user', id: 'u2', role: 'editor' }] }],
    })
    expect(at).to.be.within(before, Date.now())
    expect(asked).to.deep.equal([[ORG, ORG]])
  })

  it('says that an organization does not exist, and asks for no projects', async () => {
    live(false)
    setProjectRepository({ listWithLinkedKb: async () => expect.fail('asked') } as never)
    let message = ''
    await projectCollections(ORG).catch((e: Error) => (message = e.message))
    expect(message).to.match(/does not exist/)
  })

  it('needs an organization and a file, and reads nothing without them', async () => {
    for (const args of [[], [ORG], [ORG, 'a', 'b']]) {
      const lines: string[] = []
      expect(await main(args, (line) => lines.push(line))).to.equal(2)
      expect(lines).to.deep.equal([USAGE])
    }
  })
})
