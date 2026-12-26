import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import mongoose from 'mongoose'
import { ProjectService } from '../../../../src/modules/projects/services/project.service'
import { Project } from '../../../../src/modules/projects/schema/project.schema'
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema'
import {
  accessibleProjectIdsFor,
  applyProjectScope,
  loadProjectForSession,
  projectSearchFilters,
  resolveProjectLink,
  newChatProjectVisibility,
  movedChatProjectVisibility,
  resolveMovedChatProjectVisibility,
  PROJECT_ID_UNASSIGNED,
  AGENT_CHAT_NOT_IN_PROJECT_MESSAGE,
} from '../../../../src/modules/enterprise_search/utils/project-context'
import {
  ConflictError,
  ForbiddenError,
  NotFoundError,
} from '../../../../src/libs/errors/http.errors'
import { ProjectsFeature } from '../../../../src/modules/projects/utils/projects-feature'
import { getProjectRepository } from '../../../../src/libs/repositories/project'
import { itAsOrg } from '../../../helpers/request-org-context'
import {
  registerProjectSearchCarriedIds,
  registerScopeFiltersView,
  type ProjectSearchCarriedIds,
  type ScopeFiltersView,
} from '../../../../src/modules/enterprise_search/utils/stored-scope'

const NO_TEAMS = { resolveTeamIds: async () => [] as string[] }

const ORG_ID = new mongoose.Types.ObjectId().toString()
// The project store acts for the org the request runs as.
const it = itAsOrg(ORG_ID)
const USER_ID = new mongoose.Types.ObjectId().toString()
const PROJECT_ID = new mongoose.Types.ObjectId().toString()
const ASSISTANT = { kind: 'assistant' } as const
const AGENT = { kind: 'agent', agentKey: 'agent-1' } as const

function makeProject(overrides: Record<string, any> = {}): any {
  return {
    _id: new mongoose.Types.ObjectId(PROJECT_ID),
    orgId: new mongoose.Types.ObjectId(ORG_ID),
    userId: new mongoose.Types.ObjectId(USER_ID),
    instructions: undefined,
    knowledgeScope: undefined,
    tools: [],
    linkedKnowledgeBaseId: null,
    chatSharing: 'private',
    ...overrides,
  }
}

describe('project-context', () => {
  // The Projects flag is read from the worker's settings store, which an earlier test file in the same
  // worker may have connected (flag off by default). These tests are about project context, so the flag
  // is on unless a test turns it off.
  let projectsEnabled: sinon.SinonStub
  beforeEach(() => {
    projectsEnabled = sinon.stub(ProjectsFeature, 'isEnabled').resolves(true)
  })
  afterEach(() => {
    sinon.restore()
  })

  it('exports the "unassigned" sentinel matching the query-filter convention', () => {
    expect(PROJECT_ID_UNASSIGNED).to.equal('unassigned')
  })

  // -----------------------------------------------------------------------
  // applyProjectScope
  // -----------------------------------------------------------------------
  describe('applyProjectScope', () => {
    it('no-ops when project is undefined', () => {
      const payload: Record<string, unknown> = { filters: { apps: ['a'] } }
      applyProjectScope(payload, undefined)
      expect(payload).to.deep.equal({ filters: { apps: ['a'] } })
    })

    it('an entry that is no id counts as a choice, and selects nothing', () => {
      const project = makeProject({ knowledgeScope: { apps: ['a'], kb: ['kb-1'] } } as never)
      for (const key of ['apps', 'kb', 'records']) {
        const payload: Record<string, unknown> = { filters: { [key]: [undefined] } }
        applyProjectScope(payload, project)
        expect(payload.filters, key).to.deep.include({ apps: [], kb: [] })
        expect(payload.strictScope).to.equal(true)
      }
    })

    it('sets projectInstructions when the project has instructions', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject({ instructions: '  Be concise.  ' }))
      expect(payload.projectInstructions).to.equal('Be concise.')
    })

    it('does not set projectInstructions for a blank/whitespace-only instructions field', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject({ instructions: '   ' }))
      expect(payload.projectInstructions).to.be.undefined
    })

    it('names the project its instructions came from, so the answer can be labelled with that project', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject({ instructions: 'Be concise.' }))
      expect(payload.projectInstructions).to.equal('Be concise.')
      // As text: the stored id may be an ObjectId, and the AI backend reads a string.
      expect(payload.projectId).to.equal(PROJECT_ID)
    })

    it('names no project when the project gives the prompt no instructions', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject({ instructions: '   ' }))
      expect(payload).to.not.have.property('projectId')
    })

    it('defaults filters.apps/kb to the whole project knowledgeScope when the request carried none', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] } }),
      )
      expect(payload.filters).to.deep.equal({ apps: ['app-1'], kb: ['kb-1'] })
    })

    it('a stand-in for a source the caller cannot open counts as picked and is not sent on', () => {
      const payload: Record<string, unknown> = { filters: { apps: [], kb: [], records: ['hidden-0123'] } }
      applyProjectScope(payload, makeProject({ knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] } }))
      expect(payload.filters).to.deep.equal({ apps: [], kb: [], records: [] })
    })

    it('intersects a non-empty request filter with the project scope (narrow only)', () => {
      const payload: Record<string, unknown> = { filters: { apps: ['app-1', 'outside-app'] } }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1', 'app-2'] } }),
      )
      expect(payload.filters).to.deep.equal({ apps: ['app-1'], kb: [] })
    })

    it('sends apps: [] when the request narrows to ids outside the project scope', () => {
      const payload: Record<string, unknown> = { filters: { apps: ['outside-app'] } }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'] } }),
      )
      expect(payload.filters).to.deep.equal({ apps: [], kb: [] })
    })

    it('adds the linked hidden Collection id into filters.kb alongside any explicitly scoped kb ids', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(
        payload,
        makeProject({
          knowledgeScope: { kb: ['kb-1'] },
          linkedKnowledgeBaseId: 'hidden-kb-1',
        }),
      )
      expect(payload.filters).to.deep.equal({ apps: [], kb: ['kb-1', 'hidden-kb-1'] })
    })

    it('always includes the linked hidden Collection id even when the request narrowed kb to a different subset', () => {
      const payload: Record<string, unknown> = { filters: { kb: ['kb-1'] } }
      applyProjectScope(
        payload,
        makeProject({
          knowledgeScope: { kb: ['kb-1', 'kb-2'] },
          linkedKnowledgeBaseId: 'hidden-kb-1',
        }),
      )
      expect(payload.filters).to.deep.equal({ apps: [], kb: ['kb-1', 'hidden-kb-1'] })
    })

    it('de-duplicates the linked hidden Collection id when it is already in knowledgeScope.kb', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(
        payload,
        makeProject({
          knowledgeScope: { kb: ['hidden-kb-1'] },
          linkedKnowledgeBaseId: 'hidden-kb-1',
        }),
      )
      expect(payload.filters).to.deep.equal({ apps: [], kb: ['hidden-kb-1'] })
    })

    it('keeps a deselected dimension empty once the request names another source', () => {
      const project = makeProject({
        knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] },
        linkedKnowledgeBaseId: 'hidden-kb-1',
      })
      const collectionsOnly: Record<string, unknown> = { filters: { apps: [], kb: ['kb-1'] } }
      applyProjectScope(collectionsOnly, project)
      expect(collectionsOnly.filters).to.deep.equal({ apps: [], kb: ['kb-1', 'hidden-kb-1'] })

      const connectorsOnly: Record<string, unknown> = { filters: { apps: ['app-1'], kb: [] } }
      applyProjectScope(connectorsOnly, project)
      expect(connectorsOnly.filters).to.deep.equal({ apps: ['app-1'], kb: ['hidden-kb-1'] })
    })

    it('keeps apps/kb empty when the request selects below app level (never the whole project)', () => {
      const payload: Record<string, unknown> = { filters: { records: ['folder-1'] } }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] } }),
      )
      expect(payload.filters).to.deep.equal({ records: ['folder-1'], apps: [], kb: [] })
    })

    it('sends the project sources as the allow-list for a selection below app level', () => {
      const payload: Record<string, unknown> = {
        filters: { apps: ['app-1', 'outside-app'], recordGroups: ['group-1'] },
      }
      applyProjectScope(
        payload,
        makeProject({
          knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] },
          linkedKnowledgeBaseId: 'kb-linked',
        }),
      )
      expect(payload.filters).to.deep.equal({
        recordGroups: ['group-1'],
        apps: ['app-1'],
        kb: ['kb-linked'],
      })
      expect(payload.allowedFilters).to.deep.equal({
        apps: ['app-1', 'kb-1', 'kb-linked'],
        recordGroups: [],
        records: [],
      })
    })

    it('searches what the project lists below app level when the request selected nothing', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(
        payload,
        makeProject({
          knowledgeScope: { apps: ['app-1'], kb: [], recordGroups: ['group-1'], records: ['folder-1'] },
        }),
      )
      expect(payload.filters).to.deep.equal({
        apps: ['app-1'],
        kb: [],
        recordGroups: ['group-1'],
        records: ['folder-1'],
      })
      expect(payload.allowedFilters).to.deep.equal({
        apps: ['app-1'],
        recordGroups: ['group-1'],
        records: ['folder-1'],
      })
    })

    describe('ids a build adds to filters for its own search', () => {
      const ADDED = 'added-id'
      let previous: ScopeFiltersView
      beforeEach(() => {
        previous = registerScopeFiltersView((filters) => {
          const exact = filters.recordsExact
          if (!Array.isArray(exact) || !exact.includes(ADDED)) return filters
          const chosen = { ...filters }
          delete chosen.recordsExact
          return chosen
        })
      })
      afterEach(() => {
        registerScopeFiltersView(previous)
      })

      it('are not a selection: the turn searches the whole project, with the added ids kept', () => {
        const payload: Record<string, unknown> = { filters: { recordsExact: [ADDED] } }
        applyProjectScope(
          payload,
          makeProject({
            knowledgeScope: { apps: ['app-1'], kb: ['kb-1'], recordGroups: ['group-1'], records: ['folder-1'] },
          }),
        )
        expect(payload.filters).to.deep.equal({
          recordsExact: [ADDED],
          apps: ['app-1'],
          kb: ['kb-1'],
          recordGroups: ['group-1'],
          records: ['folder-1'],
        })
        expect(payload.strictScope).to.equal(true)
      })

      it('still get the project bound when the project lists nothing below app level', () => {
        const payload: Record<string, unknown> = { filters: { recordsExact: [ADDED] } }
        applyProjectScope(payload, makeProject({ knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] } }))
        expect(payload.filters).to.deep.equal({ recordsExact: [ADDED], apps: ['app-1'], kb: ['kb-1'] })
        expect(payload.allowedFilters).to.deep.equal({ apps: ['app-1', 'kb-1'], recordGroups: [], records: [] })
      })

      it('are judged on the whole filters, and the view cannot change what is sent', () => {
        registerScopeFiltersView((filters) => {
          const exact = filters.recordsExact
          if (!Array.isArray(exact) || !(filters.apps as unknown[] | undefined)?.includes('app-1')) return filters
          ;(filters.recordsExact as unknown[]).length = 0
          delete filters.recordsExact
          return filters
        })
        const payload: Record<string, unknown> = { filters: { apps: ['app-1'], recordsExact: [ADDED] } }
        applyProjectScope(payload, makeProject({ knowledgeScope: { apps: ['app-1'] } }))
        expect(payload.filters).to.deep.equal({ recordsExact: [ADDED], apps: ['app-1'], kb: [] })
      })

      it('under a key the project also lists join the project list, which is still searched', () => {
        registerScopeFiltersView((filters) => {
          const records = filters.records
          if (!Array.isArray(records) || !records.includes(ADDED)) return filters
          const chosen = { ...filters }
          delete chosen.records
          return chosen
        })
        const payload: Record<string, unknown> = { filters: { records: [ADDED] } }
        applyProjectScope(payload, makeProject({ knowledgeScope: { apps: ['app-1'], recordGroups: ['group-1'], records: ['folder-1'] } }))
        expect(payload.filters).to.deep.equal({ records: [ADDED, 'folder-1'], recordGroups: ['group-1'], apps: ['app-1'], kb: [] })
        expect(payload.allowedFilters).to.deep.equal({ apps: ['app-1'], recordGroups: ['group-1'], records: ['folder-1'] })
      })

      it('leave a selection the caller made beside them a selection', () => {
        const payload: Record<string, unknown> = { filters: { recordsExact: [ADDED], records: ['folder-1'] } }
        applyProjectScope(
          payload,
          makeProject({ knowledgeScope: { apps: ['app-1'], records: ['folder-1'] } }),
        )
        expect(payload.filters).to.deep.equal({ recordsExact: [ADDED], records: ['folder-1'], apps: [], kb: [] })
        expect(payload.allowedFilters).to.deep.equal({ apps: ['app-1'], recordGroups: [], records: ['folder-1'] })
      })

      it('are read as a selection when no view claims them', () => {
        registerScopeFiltersView(previous)
        const payload: Record<string, unknown> = { filters: { recordsExact: [ADDED] } }
        applyProjectScope(payload, makeProject({ knowledgeScope: { apps: ['app-1'] } }))
        expect(payload.filters).to.deep.equal({ recordsExact: [ADDED], apps: [], kb: [] })
      })
    })

    it('does not add back what the project lists below app level once the request narrowed the turn', () => {
      const payload: Record<string, unknown> = { filters: { apps: ['app-1'] } }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'], records: ['folder-1'] } }),
      )
      expect(payload.filters).to.deep.equal({ apps: ['app-1'], kb: [] })
      expect(payload).to.not.have.property('allowedFilters')
    })

    it('sends the whole project scope to check a selection made in the request against', () => {
      const payload: Record<string, unknown> = { filters: { records: ['picked'] } }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'], records: ['folder-1'] } }),
      )
      expect(payload.filters).to.deep.equal({ records: ['picked'], apps: [], kb: [] })
      expect(payload.allowedFilters).to.deep.equal({
        apps: ['app-1'],
        recordGroups: [],
        records: ['folder-1'],
      })
    })

    // A source named with @ from outside the project (pasted, or written before the chat joined it): the menu cannot
    // offer it, and the server keeps it out whatever the request carries.
    it('bounds a source named from outside the project', () => {
      const payload: Record<string, unknown> = {
        filters: { apps: ['outside-app'], kb: ['outside-kb'], records: ['outside-record'] },
      }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] }, linkedKnowledgeBaseId: 'kb-linked' }),
      )
      const filters = payload.filters as Record<string, string[]>
      // The outside record is still the turn's selection, so the bound below decides it.
      expect(filters.records).to.deep.equal(['outside-record'])
      expect(filters.apps).to.deep.equal([])
      expect(filters.kb).to.deep.equal(['kb-linked'])
      expect(payload.allowedFilters).to.deep.equal({
        apps: ['app-1', 'kb-1', 'kb-linked'],
        recordGroups: [],
        records: [],
      })
      expect(payload.strictScope).to.equal(true)
    })

    it('keeps a project file named in the question', () => {
      const payload: Record<string, unknown> = { filters: { apps: [], kb: [], records: ['brief'] } }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'] }, linkedKnowledgeBaseId: 'kb-linked' }),
      )
      expect(payload.filters).to.deep.equal({ records: ['brief'], apps: [], kb: ['kb-linked'] })
      expect((payload.allowedFilters as Record<string, string[]>).apps).to.include('kb-linked')
    })

    it('bounds a selection to nothing in a project that lists no source', () => {
      const payload: Record<string, unknown> = { filters: { records: ['picked'] } }
      applyProjectScope(payload, makeProject())
      expect(payload.allowedFilters).to.deep.equal({ apps: [], recordGroups: [], records: [] })
    })

    it('sends no allow-list when the request selects whole apps only', () => {
      const payload: Record<string, unknown> = { filters: { apps: ['app-1'] } }
      applyProjectScope(payload, makeProject({ knowledgeScope: { apps: ['app-1'] } }))
      expect(payload).to.not.have.property('allowedFilters')
    })

    it('treats a project collection sent under apps as a collection', () => {
      const payload: Record<string, unknown> = { filters: { apps: ['app-1', 'kb-1'] } }
      applyProjectScope(
        payload,
        makeProject({ knowledgeScope: { apps: ['app-1'], kb: ['kb-1', 'kb-2'] } }),
      )
      expect(payload.filters).to.deep.equal({ apps: ['app-1'], kb: ['kb-1'] })
    })

    it('preserves non-apps/kb filter keys the request carried (e.g. metadata filters)', () => {
      const payload: Record<string, unknown> = { filters: { departments: ['eng'] } }
      applyProjectScope(payload, makeProject({ knowledgeScope: { apps: ['app-1'] } }))
      expect(payload.filters).to.deep.equal({ departments: ['eng'], apps: ['app-1'], kb: [] })
    })

    it('produces empty apps/kb (never "search everything") when the project has no scope at all', () => {
      const payload: Record<string, unknown> = { filters: { apps: ['request-app'] } }
      applyProjectScope(payload, makeProject())
      expect(payload.filters).to.deep.equal({ apps: [], kb: [] })
    })

    it('always sets strictScope: true so an empty scope stays empty at retrieval time', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject())
      expect(payload.strictScope).to.equal(true)
    })

    it('includes the linked KB even when no connectors are selected (files-only project)', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(
        payload,
        makeProject({ linkedKnowledgeBaseId: 'hidden-kb-1' }),
      )
      expect(payload.filters).to.deep.equal({ apps: [], kb: ['hidden-kb-1'] })
      expect(payload.strictScope).to.equal(true)
    })

    it('includes the linked KB after a file re-upload (no connectors, no explicit kb scope)', () => {
      const payload: Record<string, unknown> = { filters: { apps: [], kb: [] } }
      applyProjectScope(
        payload,
        makeProject({ linkedKnowledgeBaseId: 'hidden-kb-1' }),
      )
      expect(payload.filters).to.deep.equal({ apps: [], kb: ['hidden-kb-1'] })
    })

    it('includes the linked KB alongside a selected connector', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(
        payload,
        makeProject({
          knowledgeScope: { apps: ['rag-wiki'] },
          linkedKnowledgeBaseId: 'hidden-kb-1',
        }),
      )
      expect(payload.filters).to.deep.equal({ apps: ['rag-wiki'], kb: ['hidden-kb-1'] })
    })

    it('never drops the linked KB even when the request narrows kb to an empty set', () => {
      const payload: Record<string, unknown> = { filters: { kb: ['unrelated-kb'] } }
      applyProjectScope(
        payload,
        makeProject({
          knowledgeScope: { kb: [] },
          linkedKnowledgeBaseId: 'hidden-kb-1',
        }),
      )
      expect((payload.filters as any).kb).to.deep.equal(['hidden-kb-1'])
    })

    it('defaults tools to the whole project tool list when the request carried none', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject({ tools: ['project-tool'] }))
      expect(payload.tools).to.deep.equal(['project-tool'])
    })

    it('intersects a non-empty request tool list with the project tool list (narrow only)', () => {
      const payload: Record<string, unknown> = { tools: ['project-tool', 'outside-tool'] }
      applyProjectScope(payload, makeProject({ tools: ['project-tool', 'other-project-tool'] }))
      expect(payload.tools).to.deep.equal(['project-tool'])
    })

    it('treats an explicit empty tools array the same as "not narrowed" (falls back to the whole project set)', () => {
      const payload: Record<string, unknown> = { tools: [] }
      applyProjectScope(payload, makeProject({ tools: ['project-tool'] }))
      expect(payload.tools).to.deep.equal(['project-tool'])
    })

    it('sets tools to [] when the project has none configured', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject({ tools: [] }))
      expect(payload.tools).to.deep.equal([])
    })

    // The composer sends bare fullNames; older projects persisted `instanceId:fullName`.
    it('matches a bare request tool against a legacy instance-prefixed project tool', () => {
      const payload: Record<string, unknown> = { tools: ['slack.send_message'] }
      applyProjectScope(payload, makeProject({ tools: ['inst-1:slack.send_message', 'inst-2:jira.create_issue'] }))
      expect(payload.tools).to.deep.equal(['slack.send_message'])
    })

    it('emits bare fullNames (deduped) when falling back to a legacy prefixed project tool list', () => {
      const payload: Record<string, unknown> = {}
      applyProjectScope(payload, makeProject({ tools: ['inst-1:slack.send_message', 'inst-2:slack.send_message'] }))
      expect(payload.tools).to.deep.equal(['slack.send_message'])
    })

    it('strips an instance prefix off request tools before intersecting', () => {
      const payload: Record<string, unknown> = { tools: ['inst-9:slack.send_message', 'inst-9:outside.tool'] }
      applyProjectScope(payload, makeProject({ tools: ['slack.send_message'] }))
      expect(payload.tools).to.deep.equal(['slack.send_message'])
    })
  })

  // -----------------------------------------------------------------------
  // projectSearchFilters (a search inside a project must not reach the whole org)
  // -----------------------------------------------------------------------
  describe('projectSearchFilters', () => {
    const scoped = () =>
      makeProject({
        knowledgeScope: { apps: ['app-1'], kb: ['kb-1'], recordGroups: ['rg-1'], records: ['rec-1'] },
        linkedKnowledgeBaseId: 'linked-kb',
      })

    it('an empty request searches the whole project, its own files included, strictly', () => {
      expect(projectSearchFilters({ apps: [], kb: [] }, scoped())).to.deep.equal({
        apps: ['app-1'],
        kb: ['kb-1', 'linked-kb'],
        recordGroups: ['rg-1'],
        records: ['rec-1'],
        strictScope: true,
      })
    })

    it('no filters at all reads the same as empty ones', () => {
      expect(projectSearchFilters(undefined, scoped())).to.deep.equal(
        projectSearchFilters({ apps: [], kb: [] }, scoped()),
      )
    })

    it('narrows apps and collections to the project, never adds to them', () => {
      const out = projectSearchFilters({ apps: ['app-1', 'org-wide-app'], kb: ['other-project-kb'] }, scoped())
      expect(out.apps).to.deep.equal(['app-1'])
      expect(out.kb).to.deep.equal(['linked-kb'])
      expect(out.strictScope).to.equal(true)
    })

    it('keeps a record group, folder or record only when the project lists it', () => {
      const out = projectSearchFilters(
        { apps: [], kb: [], recordGroups: ['rg-1', 'rg-elsewhere'], records: ['folder-elsewhere'], recordsExact: ['rec-1'] },
        scoped(),
      )
      expect(out.recordGroups).to.deep.equal(['rg-1'])
      expect(out).to.not.have.property('records')
      expect(out.recordsExact).to.deep.equal(['rec-1'])
      expect(out.apps).to.deep.equal([])
      expect(out.kb).to.deep.equal(['linked-kb'])
    })

    it('refuses a request that picks only sources the caller cannot open, and never searches the whole project for it', () => {
      const standIn = `hidden-${'0'.repeat(32)}`
      for (const records of [[standIn], [standIn, 'folder-elsewhere']]) {
        expect(() => projectSearchFilters({ apps: [], kb: [], records }, scoped())).to.throw(
          'Nothing in your selection is available to search',
        )
      }
      // Picked next to one that can be searched, it adds nothing.
      const out = projectSearchFilters({ apps: ['app-1'], kb: [], records: [standIn] }, scoped())
      expect(out.apps).to.deep.equal(['app-1'])
      expect(out).to.not.have.property('records')
    })

    it('keeps the other filters, which only narrow', () => {
      const people = [{ roles: ['author'], ids: ['u-1'] }]
      expect(projectSearchFilters({ apps: [], kb: [], people }, scoped()).people).to.deep.equal(people)
    })

    it('does not change the filters it was given', () => {
      const filters = { apps: ['org-wide-app'], kb: [], records: ['folder-elsewhere'] }
      projectSearchFilters(filters, scoped())
      expect(filters).to.deep.equal({ apps: ['org-wide-app'], kb: [], records: ['folder-elsewhere'] })
    })

    // A chat that deselects one kind of source sends that list empty: it must not come back as the whole project.
    it('a Collection-only narrowing does not bring back the deselected connectors', () => {
      const out = projectSearchFilters({ apps: [], kb: ['kb-1'] }, scoped())
      expect(out.apps).to.deep.equal([])
      expect(out.kb).to.deep.equal(['kb-1', 'linked-kb'])
      expect(out).to.not.have.property('recordGroups')
    })

    it('a connector-only narrowing does not bring back the deselected Collections, but keeps the linked one', () => {
      const out = projectSearchFilters({ apps: ['app-1'], kb: [] }, scoped())
      expect(out.apps).to.deep.equal(['app-1'])
      expect(out.kb).to.deep.equal(['linked-kb'])
      expect(out).to.not.have.property('records')
    })

    it('a people refinement with no source named still searches the whole project', () => {
      const people = [{ roles: ['author'], ids: ['u-1'] }]
      const out = projectSearchFilters({ apps: [], kb: [], people }, scoped())
      expect(out).to.deep.equal({
        people,
        apps: ['app-1'],
        kb: ['kb-1', 'linked-kb'],
        recordGroups: ['rg-1'],
        records: ['rec-1'],
        strictScope: true,
      })
    })

    // Turning every source off is not resetting to the defaults: only the project's own files are searched.
    it('a request with every source turned off searches only the project\'s own files', () => {
      const people = [{ roles: ['author'], ids: ['u-1'] }]
      expect(projectSearchFilters({ apps: [], kb: [], people }, scoped(), true)).to.deep.equal({
        people,
        apps: [],
        kb: ['linked-kb'],
        strictScope: true,
      })
    })

    it('a project with no sources and no files searches nothing', () => {
      expect(projectSearchFilters({ apps: ['org-wide-app'], kb: [] }, makeProject())).to.deep.equal({
        apps: [],
        kb: [],
        strictScope: true,
      })
    })

    describe('ids an edition carries for its own search', () => {
      const ADDED = 'added-id'
      let previous: ProjectSearchCarriedIds
      beforeEach(() => {
        previous = registerProjectSearchCarriedIds((filters) => {
          const exact = filters.recordsExact
          return Array.isArray(exact) && exact.includes(ADDED) ? { recordsExact: [ADDED] } : {}
        })
      })
      afterEach(() => {
        registerProjectSearchCarriedIds(previous)
      })

      // Dropping them would leave the edition's search without its list, so it would answer from the whole project.
      it('are kept as sent, though the project does not list them', () => {
        const out = projectSearchFilters({ apps: [], kb: [], recordsExact: [ADDED] }, scoped())
        expect(out.recordsExact).to.deep.equal([ADDED])
        expect(out.strictScope).to.equal(true)
      })

      // They are not a selection: a search whose only ids are carried still covers the whole project.
      it('are not a selection: alone, the search still covers the whole project', () => {
        expect(projectSearchFilters({ apps: [], kb: [], recordsExact: [ADDED] }, scoped())).to.deep.equal({
          recordsExact: [ADDED],
          apps: ['app-1'],
          kb: ['kb-1', 'linked-kb'],
          recordGroups: ['rg-1'],
          records: ['rec-1'],
          strictScope: true,
        })
      })

      it('keep the caller\'s own ids on the same key narrowed to the project', () => {
        const out = projectSearchFilters({ apps: [], kb: [], recordsExact: [ADDED, 'rec-1', 'rec-elsewhere'] }, scoped())
        expect(out.recordsExact).to.deep.equal([ADDED, 'rec-1'])
      })

      it('leave a selection under another key narrowed to the project', () => {
        const out = projectSearchFilters(
          { apps: [], kb: [], recordsExact: [ADDED], records: ['folder-elsewhere'], recordGroups: ['rg-1', 'rg-elsewhere'] },
          scoped(),
        )
        expect(out.recordsExact).to.deep.equal([ADDED])
        expect(out).to.not.have.property('records')
        expect(out.recordGroups).to.deep.equal(['rg-1'])
      })

      it('are dropped like any unlisted id when nothing is registered', () => {
        registerProjectSearchCarriedIds(previous)
        const out = projectSearchFilters({ apps: [], kb: [], recordsExact: [ADDED, 'rec-1'] }, scoped())
        expect(out.recordsExact).to.deep.equal(['rec-1'])
      })

      // The stored-scope view is about what a chat replays, not about what a search may reach: it never widens a search.
      it('are dropped when only a scope view leaves them out', () => {
        registerProjectSearchCarriedIds(previous)
        const view = registerScopeFiltersView((filters) => {
          const chosen = { ...filters }
          delete chosen.recordsExact
          return chosen
        })
        try {
          const out = projectSearchFilters({ apps: [], kb: [], recordsExact: [ADDED] }, scoped())
          expect(out).to.not.have.property('recordsExact')
        } finally {
          registerScopeFiltersView(view)
        }
      })
    })
  })

  // -----------------------------------------------------------------------
  // resolveProjectLink
  // -----------------------------------------------------------------------
  describe('resolveProjectLink', () => {
    it('refuses a new project chat while Projects is turned off, before any access check', async () => {
      projectsEnabled.resolves(false)
      const accessStub = sinon.stub(ProjectService, 'assertAccess')
      try {
        await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID })
        expect.fail('expected ForbiddenError')
      } catch (error) {
        expect(error).to.be.instanceOf(ForbiddenError)
      }
      expect(accessStub.called).to.equal(false)
    })

    it("refuses an agent's first send into a project, before the Projects flag or any project access check", async () => {
      const accessStub = sinon.stub(ProjectService, 'assertAccess')
      const body = { projectId: PROJECT_ID }
      // The send is an agent's and names a project.
      expect(AGENT.kind).to.equal('agent')
      expect(body.projectId).to.equal(PROJECT_ID)
      const refused = await resolveProjectLink(AGENT, ORG_ID, USER_ID, body).then(
        () => undefined,
        (error: unknown) => error,
      )
      expect(refused).to.be.instanceOf(ForbiddenError)
      expect((refused as ForbiddenError).message).to.equal(AGENT_CHAT_NOT_IN_PROJECT_MESSAGE)
      expect(projectsEnabled.called).to.equal(false)
      expect(accessStub.called).to.equal(false)
    })

    it("leaves an agent's first send outside any project alone", async () => {
      expect(await resolveProjectLink(AGENT, ORG_ID, USER_ID, { projectVisibility: 'project' })).to.deep.equal({})
    })

    it('returns {} when the body has no projectId', async () => {
      const result = await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, {})
      expect(result).to.deep.equal({})
    })

    it('resolves projectVisibility "private" by default when project.chatSharing is private', async () => {
      const project = makeProject({ chatSharing: 'private' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'owner', project })
      const result = await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID })
      expect(result.projectId).to.equal(PROJECT_ID)
      expect(result.projectVisibility).to.equal('private')
      expect(result.project).to.equal(project)
    })

    it('defaults projectVisibility to "project" when project.chatSharing is "members"', async () => {
      const project = makeProject({ chatSharing: 'members' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project })
      const result = await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID })
      expect(result.projectVisibility).to.equal('project')
    })

    it('an explicit body.projectVisibility overrides the chatSharing-derived default', async () => {
      const project = makeProject({ chatSharing: 'members' })
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'editor', project })
      const result = await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, {
        projectId: PROJECT_ID,
        projectVisibility: 'private',
      })
      expect(result.projectVisibility).to.equal('private')
    })

    it('propagates assertAccess rejection (e.g. NotFoundError for no-access project)', async () => {
      sinon.stub(ProjectService, 'assertAccess').rejects(new NotFoundError('Project not found'))
      try {
        await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID })
        expect.fail('Expected rejection')
      } catch (error) {
        expect(error).to.be.instanceOf(NotFoundError)
      }
    })

    it('refuses a token without project:read before checking the project, and says it was a scope denial', async () => {
      const accessStub = sinon.stub(ProjectService, 'assertAccess')
      const onScopeDenied = sinon.spy()
      try {
        await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID }, {
          ...NO_TEAMS,
          oauthScopes: ['conversation:chat'],
          onScopeDenied,
        })
        expect.fail('Expected rejection')
      } catch (error) {
        expect(error).to.be.instanceOf(ForbiddenError)
      }
      expect(accessStub.called).to.equal(false)
      expect(onScopeDenied.calledOnce, 'the audit row is flagged as a scope denial').to.equal(true)
    })

    it('accepts a token that carries project:read', async () => {
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project: makeProject() })
      const result = await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID }, {
        ...NO_TEAMS,
        oauthScopes: ['conversation:chat', 'project:read'],
      })
      expect(result.projectId).to.equal(PROJECT_ID)
    })

    it('checks access with the caller\'s team ids', async () => {
      const stub = sinon
        .stub(ProjectService, 'assertAccess')
        .resolves({ role: 'viewer', project: makeProject() })
      await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID }, {
        resolveTeamIds: async () => ['team-1'],
      })
      expect(stub.firstCall.args[4]).to.deep.equal(['team-1'])
    })

    it('refuses a new chat in an archived project', async () => {
      sinon
        .stub(ProjectService, 'assertAccess')
        .resolves({ role: 'owner', project: makeProject({ isArchived: true }) })
      try {
        await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: PROJECT_ID })
        expect.fail('Expected rejection')
      } catch (error) {
        expect(error).to.be.instanceOf(ConflictError)
      }
    })

    it('ignores a non-string projectId in the body', async () => {
      const result = await resolveProjectLink(ASSISTANT, ORG_ID, USER_ID, { projectId: 123 })
      expect(result).to.deep.equal({})
    })
  })

  // -----------------------------------------------------------------------
  // loadProjectForSession
  // -----------------------------------------------------------------------
  describe('loadProjectForSession', () => {
    it('runs a follow-up without project context while Projects is turned off, keeping the link', async () => {
      projectsEnabled.resolves(false)
      const accessStub = sinon.stub(ProjectService, 'assertAccess')
      const updateStub = sinon.stub(ChatSession, 'updateOne')
      const result = await loadProjectForSession(ORG_ID, USER_ID, PROJECT_ID, {
        conversationId: new mongoose.Types.ObjectId(),
      })
      expect(result).to.be.undefined
      expect(accessStub.called).to.equal(false)
      expect(updateStub.called).to.equal(false)
    })

    it('returns undefined when projectId is undefined', async () => {
      const result = await loadProjectForSession(ORG_ID, USER_ID, undefined)
      expect(result).to.be.undefined
    })

    it('returns the project on successful access check', async () => {
      const project = makeProject()
      sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project })
      const result = await loadProjectForSession(ORG_ID, USER_ID, PROJECT_ID)
      expect(result).to.equal(project)
    })

    it('swallows a NotFoundError (deleted/inaccessible project) and returns undefined', async () => {
      sinon.stub(ProjectService, 'assertAccess').rejects(new NotFoundError('Project not found'))
      const result = await loadProjectForSession(ORG_ID, USER_ID, PROJECT_ID)
      expect(result).to.be.undefined
    })

    it('propagates non-HttpError operational failures (e.g. DB connectivity)', async () => {
      sinon
        .stub(ProjectService, 'assertAccess')
        .rejects(new Error('MongoNetworkError: connection refused'))
      try {
        await loadProjectForSession(ORG_ID, USER_ID, PROJECT_ID)
        expect.fail('Expected rejection')
      } catch (error: unknown) {
        expect(error).to.be.instanceOf(Error)
        expect((error as Error).message).to.include('MongoNetworkError')
      }
    })

    it('unlinks the chat when its owner lost access to a project still in use', async () => {
      const conversationId = new mongoose.Types.ObjectId()
      sinon.stub(ProjectService, 'assertAccess').rejects(new NotFoundError('Project not found'))
      sinon.stub(Project, 'exists').resolves({ _id: PROJECT_ID } as any)
      const unlinkStub = sinon.stub(ChatSession, 'updateOne').resolves({} as any)

      const result = await loadProjectForSession(ORG_ID, USER_ID, PROJECT_ID, { conversationId })

      expect(result).to.be.undefined
      const [filter, update] = unlinkStub.firstCall.args as any[]
      expect(filter._id.toString()).to.equal(conversationId.toString())
      expect(filter.projectId.toString()).to.equal(PROJECT_ID)
      expect(update).to.deep.equal({ $unset: { projectId: '', projectVisibility: '' } })
    })

    it('keeps the link when the project has team members, since a failed team lookup looks the same', async () => {
      sinon.stub(ProjectService, 'assertAccess').rejects(new NotFoundError('Project not found'))
      sinon.stub(Project, 'exists').resolves(null)
      const unlinkStub = sinon.stub(ChatSession, 'updateOne').resolves({} as any)

      await loadProjectForSession(ORG_ID, USER_ID, PROJECT_ID, {
        conversationId: new mongoose.Types.ObjectId(),
      })

      expect(unlinkStub.called).to.equal(false)
    })

    it('refuses a follow-up from a token without project:read instead of dropping the project', async () => {
      try {
        await loadProjectForSession(ORG_ID, USER_ID, PROJECT_ID, {
          caller: { ...NO_TEAMS, oauthScopes: [] },
        })
        expect.fail('Expected rejection')
      } catch (error) {
        expect(error).to.be.instanceOf(ForbiddenError)
      }
    })

    it('accepts an ObjectId projectId (as stored on the session row)', async () => {
      const project = makeProject()
      const stub = sinon.stub(ProjectService, 'assertAccess').resolves({ role: 'viewer', project })
      await loadProjectForSession(ORG_ID, USER_ID, new mongoose.Types.ObjectId(PROJECT_ID))
      expect(stub.calledWith(ORG_ID, USER_ID, PROJECT_ID, 'viewer')).to.equal(true)
    })
  })

  describe('accessibleProjectIdsFor', () => {
    it('skips the team lookup when no project in the org is shared with a team', async () => {
      sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(false)
      const idsStub = sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])
      const resolveTeamIds = sinon.stub().resolves(['team-1'])

      await accessibleProjectIdsFor(ORG_ID, USER_ID, { resolveTeamIds })

      expect(resolveTeamIds.called).to.equal(false)
      expect(idsStub.firstCall.args[2]).to.deep.equal([])
    })

    it('passes the caller\'s teams when the org shares projects with teams', async () => {
      sinon.stub(ProjectService, 'orgHasTeamMembers').resolves(true)
      const idsStub = sinon.stub(ProjectService, 'getAccessibleProjectIds').resolves([])

      await accessibleProjectIdsFor(ORG_ID, USER_ID, { resolveTeamIds: async () => ['team-1'] })

      expect(idsStub.firstCall.args[2]).to.deep.equal(['team-1'])
    })
  })

  describe('newChatProjectVisibility', () => {
    it('is the visibility the send asks for, whatever the project shows by default', () => {
      for (const chatSharing of [undefined, 'private', 'members']) {
        expect(newChatProjectVisibility('project', chatSharing)).to.equal('project')
        expect(newChatProjectVisibility('private', chatSharing)).to.equal('private')
      }
    })

    it("else the project's default: one that shows its chats to members starts them visible, any other private", () => {
      expect(newChatProjectVisibility(undefined, 'members')).to.equal('project')
      expect(newChatProjectVisibility('everyone', 'members')).to.equal('project')
      expect(newChatProjectVisibility(undefined, 'private')).to.equal('private')
      expect(newChatProjectVisibility(undefined, undefined)).to.equal('private')
      expect(newChatProjectVisibility(42, 'other')).to.equal('private')
    })
  })

  describe('movedChatProjectVisibility', () => {
    const PROJECT = new mongoose.Types.ObjectId()

    it('keeps a chat visible to its live project visible after the move', () => {
      expect(movedChatProjectVisibility({ projectId: PROJECT, projectVisibility: 'project' }, true)).to.equal('project')
      expect(movedChatProjectVisibility({ projectId: String(PROJECT), projectVisibility: 'project' }, true)).to.equal('project')
    })

    it('moves a chat visible to a project that is gone in as private', () => {
      expect(movedChatProjectVisibility({ projectId: PROJECT, projectVisibility: 'project' }, false)).to.equal('private')
    })

    it('keeps a private chat private', () => {
      expect(movedChatProjectVisibility({ projectId: PROJECT, projectVisibility: 'private' }, true)).to.equal('private')
    })

    it('keeps a chat in no project private', () => {
      expect(movedChatProjectVisibility({}, true)).to.equal('private')
      expect(movedChatProjectVisibility({ projectId: null }, true)).to.equal('private')
    })

    it('reads a chat with no stored visibility as private, as the access checks do', () => {
      expect(movedChatProjectVisibility({ projectId: PROJECT }, true)).to.equal('private')
    })

    it('reads a visibility left on a chat in no project as private', () => {
      expect(movedChatProjectVisibility({ projectVisibility: 'project' }, true)).to.equal('private')
      expect(movedChatProjectVisibility({ projectId: null, projectVisibility: 'project' }, true)).to.equal('private')
    })
  })

  describe('resolveMovedChatProjectVisibility', () => {
    const projectVisibleChat = { projectId: new mongoose.Types.ObjectId(PROJECT_ID), projectVisibility: 'project' }

    it('keeps a chat visible to a live project of the org visible', async () => {
      const getLive = sinon.stub(getProjectRepository(), 'getLive').resolves(makeProject({ orgId: ORG_ID }))
      expect(await resolveMovedChatProjectVisibility(ORG_ID, projectVisibleChat)).to.equal('project')
      expect(getLive.calledOnceWithExactly(PROJECT_ID)).to.equal(true)
    })

    it('keeps it visible when its project is archived, whose members still read its chats', async () => {
      sinon.stub(getProjectRepository(), 'getLive').resolves(makeProject({ orgId: ORG_ID, isArchived: true }))
      expect(await resolveMovedChatProjectVisibility(ORG_ID, projectVisibleChat)).to.equal('project')
    })

    it('moves it in private when its project is deleted or missing', async () => {
      sinon.stub(getProjectRepository(), 'getLive').resolves(null)
      expect(await resolveMovedChatProjectVisibility(ORG_ID, projectVisibleChat)).to.equal('private')
    })

    it('moves it in private when its project belongs to another org', async () => {
      const OTHER_ORG = new mongoose.Types.ObjectId().toString()
      sinon.stub(getProjectRepository(), 'getLive').resolves(makeProject({ orgId: OTHER_ORG }))
      expect(await resolveMovedChatProjectVisibility(ORG_ID, projectVisibleChat)).to.equal('private')
    })

    it('moves it in private when its stored project id is not an id, without a lookup', async () => {
      const getLive = sinon.stub(getProjectRepository(), 'getLive').resolves(makeProject({ orgId: ORG_ID }))
      expect(await resolveMovedChatProjectVisibility(ORG_ID, { projectId: 'not-an-id', projectVisibility: 'project' })).to.equal('private')
      expect(getLive.called).to.equal(false)
    })

    it('does not look up the project of a chat that is not visible to it', async () => {
      const getLive = sinon.stub(getProjectRepository(), 'getLive').resolves(makeProject({ orgId: ORG_ID }))
      expect(await resolveMovedChatProjectVisibility(ORG_ID, { projectId: new mongoose.Types.ObjectId(PROJECT_ID), projectVisibility: 'private' })).to.equal('private')
      expect(await resolveMovedChatProjectVisibility(ORG_ID, { projectVisibility: 'project' })).to.equal('private')
      expect(getLive.called).to.equal(false)
    })

    it('passes a failed project read on, rather than reading it as a gone project', async () => {
      sinon.stub(getProjectRepository(), 'getLive').rejects(new Error('store down'))
      let failed: unknown
      try {
        await resolveMovedChatProjectVisibility(ORG_ID, projectVisibleChat)
      } catch (error) {
        failed = error
      }
      expect((failed as Error)?.message).to.equal('store down')
    })
  })
})
