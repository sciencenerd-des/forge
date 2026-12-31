import type { ReactNode } from 'react'
import { CircleAlert, Inbox, Search } from 'lucide-react'
import type { WatchReceipt, InboxTask } from './lib/control-plane'
import { date } from './lib/workspace'

export function Heading({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <header className="heading">
      <h1>{title}</h1>
      {children && <p>{children}</p>}
    </header>
  )
}

export function Status({ value }: { value: string }) {
  const tone = ['Git checked', 'verified', 'passed', 'running', 'reachable', 'ready'].includes(value)
    ? 'good'
    : ['Deferred', 'pending', 'expired', 'complete_unverified', 'unknown', 'unconfirmed', 'no_tests'].includes(value)
      ? 'warn'
      : [
            'failed',
            'blocked',
            'offline',
            'unreachable',
            'auth_error',
            'invalid',
            'timeout',
            'test_error',
            'Receipt unavailable',
          ].includes(value)
        ? 'bad'
        : ['approved', 'checking', 'active', 'starting', 'review_ready'].includes(value)
          ? 'accent'
          : ''
  return (
    <span className={'badge ' + tone} data-active={['checking', 'running'].includes(value) || undefined}>
      <i />
      {value.replaceAll('_', ' ')}
    </span>
  )
}

export function Alert({ children }: { children: ReactNode }) {
  return children ? (
    <div className="alert" role="alert">
      <CircleAlert size={17} />
      <div>{children}</div>
    </div>
  ) : null
}

export function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="empty">
      <Inbox size={23} />
      {children}
    </div>
  )
}

export function Filter({
  label,
  value,
  onChange,
}: {
  label: string
  value: string
  onChange: (v: string) => void
}) {
  return (
    <label className="filter">
      <Search size={15} />
      <input
        aria-label={label}
        type="search"
        placeholder={label}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
    </label>
  )
}

export function Facts({ rows }: { rows: Record<string, ReactNode> }) {
  return (
    <dl>
      {Object.entries(rows).map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v ?? 'Unavailable'}</dd>
        </div>
      ))}
    </dl>
  )
}

export function Receipt({
  row,
}: {
  row: WatchReceipt & Pick<NonNullable<InboxTask['receipt']>, 'cleanup' | 'sandbox' | 'review' | 'verification_result'>
}) {
  const verification = row.sandbox?.verification
  const comparison = row.verification_result?.comparison
  const comparisonText = comparison === 'failure_to_pass' ? 'Baseline failed; candidate passed.'
    : comparison === 'regression' ? 'Regression: baseline passed; candidate failed.'
      : comparison === 'both_passed' ? 'Both baseline and candidate passed.'
        : comparison === 'both_failed' ? 'Both baseline and candidate failed.'
          : 'No complete comparison was verified.'
  const staticReview = row.sandbox?.coding?.execution === 'static_review_only' || row.sandbox?.coding?.execution === 'static_batch_review_only'
  return (
    <section className="receipt stack" aria-label="Check receipt">
      <div className="spread">
        <h3>Receipt</h3>
        <Status value={row.status} />
      </div>
      <p>
        {verification
          ? 'Independent test process evidence only. This is not proof of correctness. Nothing was applied.'
          : staticReview
          ? row.review
            ? 'Python syntax checked. Test status is not run. Review the proposed patch and run your tests separately.'
            : 'Static review did not produce a patch. Project code and tests stayed unexecuted.'
          : row.sandbox?.coding
            ? row.review
              ? 'Review the patch and the recorded test results. Nothing was applied.'
              : 'Forge could not confirm a tested candidate for review.'
            : row.sandbox
              ? 'Test process evidence only. Independent PGE verification is separate.'
              : 'Git metadata only. No project tests were run.'}
      </p>
      {row.reason && <p className="notice">{row.reason}</p>}
      {verification && (
        <section className="stack" aria-label="Independent test comparison">
          <h4>{comparisonText}</h4>
          {row.verification_result?.runs.map(run => (
            <div key={run.phase} className="panel stack" aria-label={run.phase + ' evidence'}>
              <div className="spread"><strong>{run.phase === 'baseline' ? 'Committed baseline' : 'Reviewed candidate'}</strong>
                <Status value={run.status} /></div>
              {run.reason && <p>{run.reason}</p>}
              <Facts rows={{
                'Pytest exit': run.exit_code === null ? 'Unconfirmed' : String(run.exit_code),
                'Container cleanup': run.cleanup,
                'Isolation configuration': run.isolation_config_verified ? 'Verified' : 'Unconfirmed',
                'Archive SHA-256': run.archive_sha256,
                'Container ID': run.container_id,
              }} />
            </div>
          ))}
          <p>Original review: {verification.manifest.review_task_id}</p>
        </section>
      )}
      {!verification && row.checks.map((check) => (
        <div className="spread check" key={check.name}>
          <code>{check.name}</code>
          <Status value={'exit ' + check.exit_code} />
        </div>
      ))}
      {row.syntax_errors?.map(({ attempt, path, line, column }) => (
        <p key={attempt} className="notice">
          Attempt {attempt} found a Python syntax error in <code>{path}</code>
          {line > 0 ? ' at line ' + line + (column > 0 ? ', column ' + column : '') : ''}.
        </p>
      ))}
      {row.review && (
        <div className="stack">
          <h3>Review patch · {row.sandbox?.coding?.targets?.join(', ') ?? row.sandbox?.coding?.target}</h3>
          <pre tabIndex={0} aria-label="Review-only patch">
            {row.review.patch}
          </pre>
          {staticReview && (
            <section className="stack" aria-label="Review token usage">
              <h4>Measured token usage</h4>
              {row.review.token_usage ? (
                <>
                  <p>{row.review.token_usage.total_tokens === null
                    ? 'Total tokens unavailable: provider total was invalid or inconsistent.'
                    : row.review.token_usage.total_tokens.toLocaleString() + ' tokens across the completed review.'}</p>
                  <ol aria-label="Per-turn token counts">
                    {row.review.token_usage.turns.map((turn, i) => (
                      <li key={i}>
                        Turn {i + 1}: {turn.prompt_tokens.toLocaleString()} input ·{' '}
                        {turn.completion_tokens.toLocaleString()} output ·{' '}
                        {turn.total_tokens === null ? 'total unavailable' : turn.total_tokens.toLocaleString() + ' total (' + turn.total_source + ')'}
                      </li>
                    ))}
                  </ol>
                  <p>Review-only baseline, not proof of a tested fix or efficiency improvement.</p>
                </>
              ) : <p>Output and total token counts unavailable in this older receipt.</p>}
            </section>
          )}
          <details>
            <summary>Candidate evidence</summary>
            <Facts
              rows={{
                'Typed tools': row.review.tools.join(' → '),
                'Input tokens per turn': row.review.input_tokens.join(' · '),
                'Patch SHA-256': row.review.patch_sha256,
                'Candidate SHA-256': row.review.candidate_sha256,
                ...(staticReview
                  ? { Execution: 'Not run' }
                  : { 'Test container': row.review.container_id }),
              }}
            />
          </details>
        </div>
      )}
      <Facts
        rows={{
          Commit: row.commit,
          'Receipt ID': row.id,
          Recorded: date(row.created_at),
          ...(row.scheduled_for
            ? { Scheduled: date(row.scheduled_for) + (row.deferred ? ' · Deferred' : '') }
            : {}),
          ...(row.cleanup && !staticReview
            ? { 'Container cleanup': row.cleanup + ' · Best effort, no automatic rerun' }
            : {}),
        }}
      />
    </section>
  )
}
