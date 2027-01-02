import type { Choice, Question } from '../lib/review-question'
import './review-decision.css'

export function ReviewDecision({ question, rule, onRule, preview, disabled }: {
  question: Question
  rule?: string
  onRule: (rule: string) => void
  preview: string
  disabled: boolean
}) {
  const choices: Choice[] = [...question.choices, { label: 'Keep my wording', rule: '' }]
  return (
    <fieldset className="review-decision" disabled={disabled}>
      <legend>{question.prompt}</legend>
      <p>Choose a rule to add to your goal, edit the title, or keep it as written.</p>
      <div>
        {choices.map(choice => (
          <label key={choice.label}>
            <input type="radio" name="decision" checked={rule === choice.rule}
              onChange={() => onRule(choice.rule)} />
            <span>{choice.label}{choice.example && <small>{choice.example}</small>}</span>
          </label>
        ))}
      </div>
      <div role="status">
        {rule !== undefined && (
          <>
            <small>Exact goal for this review</small>
            <strong>{preview}</strong>
            {preview.length > 120 && (
              <p>Shorten the goal by {preview.length - 120} characters or keep your wording.</p>
            )}
          </>
        )}
      </div>
    </fieldset>
  )
}
