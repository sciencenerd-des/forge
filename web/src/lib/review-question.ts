export type Choice = { label: string; rule: string; example?: string }
export type Question = { prompt: string; choices: Choice[] }

// Narrow English cues only. "Ties" can name the bug; "first" can describe
// a column. Suppress a question for a policy phrase, not an isolated word.
const roundingRules = [
  /\bhalf[ _-]?(?:to[ _-]?)?(?:up|down|even|away(?:[ _-]from[ _-]zero)?)\b/i,
  /\bties?[ -](?:to[ -](?:even|odd)|(?:away from|toward[s]?) zero|up|down)\b/i,
  /\bbanker['’]?s rounding\b/i,
  /\b(?:use|using|with|via) (?:math\.)?(?:floor|ceil(?:ing)?|trunc(?:ate)?)(?=$|[.,;:(]| (?:for|to|when|on|instead)\b)/i,
  /\bround (?:up|down|towards? zero)\b/i,
]
const duplicateRules = [
  /\b(?:keep|retain|use) (?:the )?(?:first|last) (?:occurrence|value|record|row|entry|copy)\b/i,
  /\b(?:first|last)[ -](?:write[ -])?wins\b/i,
  /\b(?:keep|retain) (?:the )?(?:first|last)(?=$|[.,;:]| (?:for|of) duplicate)/i,
  /\b(?:reject|merge|ignore) (?:all )?duplicates?\b/i,
  /\b(?:raise (?:an? )?error|error|fail) (?:on|for) duplicates?\b/i,
]

export function reviewQuestion(title: string): Question | undefined {
  if (/\bround(?:ing|ed|s)?\b(?![ -]?trip\b)/i.test(title) &&
      !roundingRules.some(rule => rule.test(title))) {
    return {
      prompt: 'How should exact halfway values round?',
      choices: [
        { label: 'Half to even', rule: 'ties to even', example: '2.5 → 2 · −2.5 → −2' },
        { label: 'Half away from zero', rule: 'ties away from zero', example: '2.5 → 3 · −2.5 → −3' },
      ],
    }
  }
  if (/\bduplicate (?:keys?|ids?|records?|rows?)\b/i.test(title) &&
      !duplicateRules.some(rule => rule.test(title))) {
    return {
      prompt: 'What should happen when an item repeats?',
      choices: [
        { label: 'Keep first', rule: 'keep first occurrence' },
        { label: 'Keep last', rule: 'keep last occurrence' },
        { label: 'Reject', rule: 'reject duplicates' },
      ],
    }
  }
}
