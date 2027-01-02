export type Choice = { label: string; rule: string; example?: string }
export type Question = { prompt: string; choices: Choice[] }

// Narrow local cues, not a model verdict. Never infer a policy from a keyword.
export function reviewQuestion(title: string): Question | undefined {
  if (/\bround(?:ing|ed|s)?\b(?![ -]?trip\b)/i.test(title) &&
      !/\b(?:half[ _-]?(?:to[ _-]?)?(?:up|down|even|away)|ties?|banker['’]?s?|floor|ceil(?:ing)?|truncate)\b/i.test(title)) {
    return {
      prompt: 'How should exact halfway values round?',
      choices: [
        { label: 'Half to even', rule: 'ties to even', example: '2.5 → 2 · −2.5 → −2' },
        { label: 'Half away from zero', rule: 'ties away from zero', example: '2.5 → 3 · −2.5 → −3' },
      ],
    }
  }
  if (/\bduplicate (?:keys?|ids?|records?|rows?)\b/i.test(title) &&
      !/\b(?:first|last|reject|raise|error|merge)\b/i.test(title)) {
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
