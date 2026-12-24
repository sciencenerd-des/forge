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
  const tone = ['verified', 'passed', 'running', 'reachable', 'ready'].includes(value)
    ? 'good'
    : ['pending', 'expired', 'complete_unverified', 'unknown', 'unconfirmed'].includes(value)
      ? 'warn'
      : [
            'failed',
            'blocked',
            'offline',
            'unreachable',
            'auth_error',
            'invalid',
            'Receipt unavailable',
          ].includes(value)
        ? 'bad'
        : ['approved', 'checking', 'active', 'starting'].includes(value)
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
  row: WatchReceipt & Pick<NonNullable<InboxTask['receipt']>, 'cleanup' | 'sandbox'>
}) {
  return (
    <section className="receipt stack" aria-label="Check receipt">
      <div className="spread">
        <h3>Receipt</h3>
        <Status value={row.status} />
      </div>
      <p>
        {row.sandbox
          ? 'Test process evidence only. Independent PGE verification is separate.'
          : 'Git metadata only. No project tests were run.'}
      </p>
      {row.reason && <p className="notice">{row.reason}</p>}
      {row.checks.map((check) => (
        <div className="spread check" key={check.name}>
          <code>{check.name}</code>
          <Status value={'exit ' + check.exit_code} />
        </div>
      ))}
      <Facts
        rows={{
          Commit: row.commit,
          'Receipt ID': row.id,
          Recorded: date(row.created_at),
          ...(row.scheduled_for
            ? { Scheduled: date(row.scheduled_for) + (row.deferred ? ' · Deferred' : '') }
            : {}),
          ...(row.cleanup
            ? { 'Container cleanup': row.cleanup + ' · Best effort, no automatic rerun' }
            : {}),
        }}
      />
    </section>
  )
}
