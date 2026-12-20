'use strict';

const assert = require('node:assert');

// Canonical week order (Sunday -> Saturday)
const WEEK_ORDER = [
  'sunday',
  'monday',
  'tuesday',
  'wednesday',
  'thursday',
  'friday',
  'saturday',
];

const SHORT_TO_FULL = new Map([
  ['sun', 'sunday'],
  ['mon', 'monday'],
  ['tue', 'tuesday'],
  ['wed', 'wednesday'],
  ['thu', 'thursday'],
  ['fri', 'friday'],
  ['sat', 'saturday'],
]);

/**
 * Parse a messy weekly-holiday text into a clean list of full day names.
 *
 * Returns:
 * - { days: string[], errors: string[], followBranch: boolean }
 *   When input is null/undefined/whitespace-only, followBranch is true and errors is [].
 *   When unknown tokens exist, they are returned in `errors` (preserving original text).
 */
function parseWeeklyHolidays(input) {
  if (input == null) {
    return { days: [], errors: [], followBranch: true };
  }
  if (typeof input !== 'string') {
    return { days: [], errors: [String(input)], followBranch: false };
  }

  const trimmedInput = input.trim();
  if (!trimmedInput) {
    return { days: [], errors: [], followBranch: true };
  }

  const rawTokens = trimmedInput.split(/[,;/]+/);
  const seen = new Set();
  const errors = [];

  for (const raw of rawTokens) {
    const token = raw.trim();
    if (!token) continue;

    const lower = token.toLowerCase();
    let fullName = null;

    if (WEEK_ORDER.includes(lower)) {
      fullName = lower;
    } else if (SHORT_TO_FULL.has(lower)) {
      fullName = SHORT_TO_FULL.get(lower);
    }

    if (!fullName) {
      errors.push(token);
    } else {
      seen.add(fullName);
    }
  }

  // If input was only delimiters like ",,, ; /", treat as empty -> follow branch
  if (seen.size === 0 && errors.length === 0) {
    return { days: [], errors: [], followBranch: true };
  }

  const days = WEEK_ORDER.filter((day) => seen.has(day));
  return { days, errors, followBranch: false };
}

// --- Tests ---
function runTests() {
  // Example 1: "Fri; sat" -> ["friday", "saturday"]
  assert.deepStrictEqual(parseWeeklyHolidays('Fri; sat'), {
    days: ['friday', 'saturday'],
    errors: [],
    followBranch: false,
  });

  // Example 2: "Firday" -> error "Firday"
  assert.deepStrictEqual(parseWeeklyHolidays('Firday'), {
    days: [],
    errors: ['Firday'],
    followBranch: false,
  });

  // Mixed delimiters (comma, semicolon, slash) + week order preservation
  assert.deepStrictEqual(parseWeeklyHolidays('sat / mon, Wed; sun'), {
    days: ['sunday', 'monday', 'wednesday', 'saturday'],
    errors: [],
    followBranch: false,
  });

  // Edge case: duplicates removed ("friday,friday")
  assert.deepStrictEqual(parseWeeklyHolidays('friday,friday, FRI'), {
    days: ['friday'],
    errors: [],
    followBranch: false,
  });

  // Edge case: "  " or null -> follow branch schedule, not an error
  assert.deepStrictEqual(parseWeeklyHolidays('  '), {
    days: [],
    errors: [],
    followBranch: true,
  });
  assert.deepStrictEqual(parseWeeklyHolidays(null), {
    days: [],
    errors: [],
    followBranch: true,
  });
  assert.deepStrictEqual(parseWeeklyHolidays(undefined), {
    days: [],
    errors: [],
    followBranch: true,
  });

  // Trailing/consecutive delimiters should not produce empty-string errors
  assert.deepStrictEqual(parseWeeklyHolidays('fri, ; sat/'), {
    days: ['friday', 'saturday'],
    errors: [],
    followBranch: false,
  });

  // Valid + invalid mixed: returns both valid days and unknown word errors
  assert.deepStrictEqual(parseWeeklyHolidays('Fri, Firday, sat'), {
    days: ['friday', 'saturday'],
    errors: ['Firday'],
    followBranch: false,
  });

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const sampleInput = 'Sat / fri, Mon; fri';
console.log('Example output:', JSON.stringify({
  input: sampleInput,
  result: parseWeeklyHolidays(sampleInput),
}));
