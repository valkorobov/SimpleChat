import { createDriver } from './driver'
import { createDraftStore } from './draftsStore'

export const drafts = createDraftStore(createDriver('drafts'))
