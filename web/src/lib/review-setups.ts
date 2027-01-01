import { strataAction, strataBatchAction, type Goal } from './workspace'

// Project-local suggestions, not an executable workflow or a task clone.
// Never spread a stored scope: that would also copy memory and old authority.
export interface ReviewSetup {
  action: typeof strataAction | typeof strataBatchAction
  files: string
  model: string
  endpoint: string
}

function validPath(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 150 && value.endsWith('.py') &&
    value.split('/').every(part => /^[A-Za-z0-9._-]{1,128}$/.test(part) &&
      !part.endsWith('.') && part.toLowerCase() !== '.git')
}

export function reviewSetups(goals: Goal[], projectId: string, checkout: string) {
  const items = new Map<string, { setup: ReviewSetup; completed: string; id: string }>()
  for (const goal of goals) {
    if (goal.unavailable || goal.project_id !== projectId) continue
    for (const task of goal.tasks) {
      const { action, receipt, sandbox } = task
      if (action !== strataAction && action !== strataBatchAction) continue
      const coding = sandbox?.coding
      if (task.session_id !== goal.id || task.project_id !== projectId ||
          task.checkout !== checkout || task.state !== 'complete' || !task.completed_at ||
          receipt?.status !== 'review_ready' || receipt.id !== task.id || receipt.project_id !== projectId ||
          receipt.review?.approval_digest !== task.digest || !task.digest ||
          receipt.review?.execution !== 'not_run' || receipt.review.syntax !== 'compiled' ||
          !coding || coding.provider !== 'strata' || coding.run_id !== task.id || coding.goal_id !== goal.id ||
          !sandbox?.commit || sandbox.commit !== receipt.commit || sandbox.image_id) continue
      const batch = action === strataBatchAction
      if (coding.execution !== (batch ? 'static_batch_review_only' : 'static_review_only')) continue
      const paths = batch ? coding.targets : [coding.target]
      if (!Array.isArray(paths) || (batch && (paths.length < 2 || paths.length > 3)) ||
          !paths.every(validPath) || new Set(paths.map(p => p.toLowerCase())).size !== paths.length) continue
      const { model, endpoint } = coding
      const port = typeof endpoint === 'string' && /^http:\/\/127\.0\.0\.1:([1-9]\d{0,4})\/v1$/.exec(endpoint)
      if (!port || Number(port[1]) > 65535 || typeof model !== 'string' ||
          !/^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,511}$/.test(model) || /^(auto$|sk-)/i.test(model)) continue
      const setup = { action, files: paths.join('\n'), model, endpoint } satisfies ReviewSetup
      const key = JSON.stringify(setup)
      const previous = items.get(key)
      if (!previous || Date.parse(previous.completed) < Date.parse(task.completed_at)) {
        items.set(key, { setup, completed: task.completed_at, id: task.id })
      }
    }
  }
  return [...items.values()].sort((a, b) => Date.parse(b.completed) - Date.parse(a.completed)).slice(0, 5)
}
