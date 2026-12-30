import { useCallback } from 'react'
import type { ProjectPreference } from './control-plane'
import { api, useFeed } from './workspace'

export function isActive(row: ProjectPreference) {
  return row.status === 'active' && row.value !== null &&
    (!row.expires_at || Date.parse(row.expires_at) > Date.now())
}
export function reference(row: ProjectPreference): string {
  return row.key + ':' + row.revision
}

export function useMemoryPreview(project: string, refs: string[] | undefined, policy: string | undefined, active: boolean, expectedProject: string) {
  const linked = refs !== undefined || policy !== undefined || !!project
  const valid = linked && project === expectedProject && !!project && policy === 'explicit_revision_projection_v1' &&
    Array.isArray(refs) && refs.length >= 1 && refs.length <= 4 &&
    new Set(refs.map(ref => ref.split(':')[0])).size === refs.length &&
    refs.every(ref => /^(export_format|answer_length|code_style|language):[1-9][0-9]{0,9}$/.test(ref) && Number(ref.split(':')[1]) <= 2147483647)
  const read = useCallback(async () => ({
    project, rows: active && valid ? await api.listPreferences(project) : [],
  }), [active, valid, project])
  const feed = useFeed(read, active && valid ? 3000 : 0, active && valid)
  const rows = feed.data?.project === project && !feed.error ? feed.data.rows.filter(isActive) : []
  const selected = (refs ?? []).map(ref => rows.find(row => reference(row) === ref))
  const ready = !!(valid && selected.length && selected.every(Boolean))
  return { linked, valid, ready, selected, error: feed.error, loading: !feed.data, refresh: feed.refresh }
}

