'use strict';

const assert = require('node:assert');

const DAY_NAMES = [
  'sunday',
  'monday',
  'tuesday',
  'wednesday',
  'thursday',
  'friday',
  'saturday',
];

const DAY_ALIASES = new Map([
  ['sun', 'sunday'],
  ['mon', 'monday'],
  ['tue', 'tuesday'],
  ['wed', 'wednesday'],
  ['thu', 'thursday'],
  ['fri', 'friday'],
  ['sat', 'saturday'],
]);

/**
 * Normalize a day name (case-insensitive, trimmed, supports 3-letter abbreviations).
 * Returns null for empty/whitespace-only inputs.
 */
function normalizeDayName(value) {
  if (typeof value !== 'string') return null;
  const cleaned = value.trim().toLowerCase();
  if (!cleaned) return null;
  if (DAY_NAMES.includes(cleaned)) return cleaned;
  if (DAY_ALIASES.has(cleaned)) return DAY_ALIASES.get(cleaned);
  throw new Error(`Invalid day name: "${value}"`);
}

/**
 * Normalize a list (or comma-separated string) of day names into a Set.
 * Empty/whitespace-only items are ignored.
 */
function normalizeDayList(input) {
  if (input == null) return new Set();
  const items = Array.isArray(input)
    ? input
    : typeof input === 'string'
      ? input.split(',')
      : [];

  const result = new Set();
  for (const item of items) {
    const day = normalizeDayName(item);
    if (day) result.add(day);
  }
  return result;
}

/**
 * Parse a YYYY-MM-DD date string into a canonical YYYY-MM-DD string and UTC weekday name.
 * Uses UTC to avoid local timezone off-by-one shifts.
 */
function parseIsoDate(dateStr) {
  if (typeof dateStr !== 'string') {
    throw new Error(`Expected YYYY-MM-DD date string, got: ${typeof dateStr}`);
  }
  const trimmed = dateStr.trim();
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(trimmed);
  if (!match) {
    throw new Error(`Invalid date format (expected YYYY-MM-DD): "${dateStr}"`);
  }

  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const utcDate = new Date(Date.UTC(year, month - 1, day));

  if (
    utcDate.getUTCFullYear() !== year ||
    utcDate.getUTCMonth() !== month - 1 ||
    utcDate.getUTCDate() !== day
  ) {
    throw new Error(`Invalid calendar date: "${dateStr}"`);
  }

  return {
    isoDate: trimmed,
    weekday: DAY_NAMES[utcDate.getUTCDay()],
  };
}

/**
 * Decide if a date is a holiday for one employee.
 *
 * Rules:
 * 1. Global or branch public holiday dates always make it a holiday.
 * 2. Employee policy (list of holiday day names) wins if non-empty.
 * 3. Else use branch working days; any day not in it is a holiday.
 * 4. Else use company default working days; any day not in it is a holiday.
 */
function isEmployeeHoliday({
  date,
  employeePolicy = [],
  branchWorkingDays = [],
  companyDefaultWorkingDays = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday'],
  globalPublicHolidays = [],
  branchPublicHolidays = [],
}) {
  const { isoDate, weekday } = parseIsoDate(date);

  const publicHolidays = new Set([
    ...globalPublicHolidays.map((d) => parseIsoDate(d).isoDate),
    ...branchPublicHolidays.map((d) => parseIsoDate(d).isoDate),
  ]);

  if (publicHolidays.has(isoDate)) {
    return { isHoliday: true, weekday, reason: 'public_holiday' };
  }

  const policyHolidays = normalizeDayList(employeePolicy);
  if (policyHolidays.size > 0) {
    const isHoliday = policyHolidays.has(weekday);
    return {
      isHoliday,
      weekday,
      reason: isHoliday ? 'employee_policy_holiday' : 'employee_policy_working',
    };
  }

  const branchWorking = normalizeDayList(branchWorkingDays);
  if (branchWorking.size > 0) {
    const isHoliday = !branchWorking.has(weekday);
    return {
      isHoliday,
      weekday,
      reason: isHoliday ? 'branch_off_day' : 'branch_working_day',
    };
  }

  const companyWorking = normalizeDayList(companyDefaultWorkingDays);
  const isHoliday = !companyWorking.has(weekday);
  return {
    isHoliday,
    weekday,
    reason: isHoliday ? 'company_default_off_day' : 'company_default_working_day',
  };
}

// --- Tests ---
function runTests() {
  const branchSatToThu = [
    'Saturday',
    'Sunday',
    'Monday',
    'Tuesday',
    'Wednesday',
    'Thursday',
  ];

  // Example 1: policy [], branch working [sat..thu], date Friday -> holiday
  // 2026-12-18 is Friday
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-18',
      employeePolicy: [],
      branchWorkingDays: branchSatToThu,
    }).isHoliday,
    true
  );

  // Example 2: policy [friday], date Saturday, branch works Saturday -> not holiday
  // 2026-12-19 is Saturday
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-19',
      employeePolicy: ['friday'],
      branchWorkingDays: branchSatToThu,
    }).isHoliday,
    false
  );

  // Real life: Saturday is working day in branch, employee has no policy -> NOT holiday
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-19',
      employeePolicy: null,
      branchWorkingDays: branchSatToThu,
    }).isHoliday,
    false
  );

  // Edge case: policy "" or only spaces -> falls back to branch working days
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-18', // Friday
      employeePolicy: '   ',
      branchWorkingDays: branchSatToThu,
    }).isHoliday,
    true
  );
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-19', // Saturday
      employeePolicy: ['', '   '],
      branchWorkingDays: branchSatToThu,
    }).isHoliday,
    false
  );

  // Fallback to company default working days when branchWorkingDays is empty
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-19', // Saturday (off in default Mon..Fri)
      employeePolicy: '',
      branchWorkingDays: [],
      companyDefaultWorkingDays: ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'],
    }).isHoliday,
    true
  );

  // Case-insensitive day names
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-18', // Friday
      employeePolicy: ['  FRIDAY '],
      branchWorkingDays: branchSatToThu,
    }).isHoliday,
    true
  );

  // Edge case: public holiday falls on a working day (even with employee policy)
  // 2026-12-21 is Monday
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-21',
      employeePolicy: ['friday'],
      branchWorkingDays: branchSatToThu,
      globalPublicHolidays: ['2026-12-21'],
    }).isHoliday,
    true
  );

  // Branch public holiday on a working day
  assert.strictEqual(
    isEmployeeHoliday({
      date: '2026-12-22', // Tuesday
      branchWorkingDays: branchSatToThu,
      branchPublicHolidays: ['2026-12-22'],
    }).isHoliday,
    true
  );

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const example = isEmployeeHoliday({
  date: '2026-12-19', // Saturday
  employeePolicy: '   ',
  branchWorkingDays: ['Saturday', 'Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday'],
  globalPublicHolidays: ['2026-12-25'],
});

console.log('Example output:', JSON.stringify({
  date: '2026-12-19',
  ...example,
}));
