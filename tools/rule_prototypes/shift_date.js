'use strict';

const assert = require('node:assert');

const TIME_ZONE = 'Asia/Dhaka';

const dhakaFormatter = new Intl.DateTimeFormat('en-CA', {
  timeZone: TIME_ZONE,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
});

/**
 * Parse "HH:MM" into minutes since midnight.
 */
function toMinutes(hhmm) {
  const match = /^(\d{2}):(\d{2})$/.exec(String(hhmm).trim());
  if (!match) {
    throw new Error(`Invalid HH:MM time: "${hhmm}"`);
  }
  const h = Number(match[1]);
  const m = Number(match[2]);
  if (h < 0 || h > 23 || m < 0 || m > 59) {
    throw new Error(`Time out of range: "${hhmm}"`);
  }
  return h * 60 + m;
}

/**
 * Convert an instant (ISO string with offset/Z or Date) into Asia/Dhaka
 * local calendar date (YYYY-MM-DD) and time-of-day (HH:MM, minutes).
 */
function toDhakaLocal(punchInstant) {
  const dateObj = punchInstant instanceof Date ? punchInstant : new Date(punchInstant);
  if (Number.isNaN(dateObj.getTime())) {
    throw new Error(`Invalid punch timestamp: "${punchInstant}"`);
  }

  const parts = {};
  for (const part of dhakaFormatter.formatToParts(dateObj)) {
    if (part.type !== 'literal') {
      parts[part.type] = part.value;
    }
  }

  const localDate = `${parts.year}-${parts.month}-${parts.day}`;
  const localTime = `${parts.hour}:${parts.minute}`;
  const localMinutes = Number(parts.hour) * 60 + Number(parts.minute);

  return { localDate, localTime, localMinutes };
}

/**
 * Add `deltaDays` to a YYYY-MM-DD calendar date safely across month/year boundaries.
 */
function addCalendarDays(isoDate, deltaDays) {
  const [y, m, d] = isoDate.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  const yyyy = dt.getUTCFullYear();
  const mm = String(dt.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(dt.getUTCDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

/**
 * Find which shift-date a punch belongs to in Asia/Dhaka local time.
 *
 * Rules:
 * - Day shift (end > start): shiftDate = punch's Dhaka local date.
 * - Overnight shift (end <= start): punches strictly before `end` belong to previous day's shift.
 * - Checkout deadline = (shiftDate + 1 day) at `shiftStart` in Asia/Dhaka.
 */
function getShiftDate({
  punchTime,
  shiftStart = '09:00',
  shiftEnd = '18:00',
}) {
  const startMin = toMinutes(shiftStart);
  const endMin = toMinutes(shiftEnd);
  const isOvernight = endMin <= startMin;

  const { localDate, localTime, localMinutes } = toDhakaLocal(punchTime);

  let shiftDate = localDate;
  if (isOvernight && localMinutes < endMin) {
    shiftDate = addCalendarDays(localDate, -1);
  }

  const checkoutDeadlineDate = addCalendarDays(shiftDate, 1);
  const checkoutDeadline = `${checkoutDeadlineDate} ${shiftStart} (${TIME_ZONE})`;

  return {
    shiftDate,
    isOvernight,
    localDate,
    localTime,
    checkoutDeadline,
  };
}

// --- Tests ---
function runTests() {
  // Example 1: 22:00-06:00, punch Dec 2 02:00 (Asia/Dhaka) -> Dec 1
  const ex1 = getShiftDate({
    punchTime: '2026-12-02T02:00:00+06:00',
    shiftStart: '22:00',
    shiftEnd: '06:00',
  });
  assert.strictEqual(ex1.shiftDate, '2026-12-01');
  assert.strictEqual(ex1.checkoutDeadline, '2026-12-02 22:00 (Asia/Dhaka)');

  // Example 2: 09:00-18:00, punch Dec 2 08:00 (Asia/Dhaka) -> Dec 2
  const ex2 = getShiftDate({
    punchTime: '2026-12-02T08:00:00+06:00',
    shiftStart: '09:00',
    shiftEnd: '18:00',
  });
  assert.strictEqual(ex2.shiftDate, '2026-12-02');
  assert.strictEqual(ex2.checkoutDeadline, '2026-12-03 09:00 (Asia/Dhaka)');

  // Edge case: punch exactly at end time (06:00) on 22:00-06:00 -> NOT before end time -> Dec 2
  const atEnd = getShiftDate({
    punchTime: '2026-12-02T06:00:00+06:00',
    shiftStart: '22:00',
    shiftEnd: '06:00',
  });
  assert.strictEqual(atEnd.shiftDate, '2026-12-02');

  // One minute before end time (05:59) -> belongs to previous day (Dec 1)
  const beforeEnd = getShiftDate({
    punchTime: '2026-12-02T05:59:00+06:00',
    shiftStart: '22:00',
    shiftEnd: '06:00',
  });
  assert.strictEqual(beforeEnd.shiftDate, '2026-12-01');

  // Edge case: UTC crosses midnight (Dec 1 23:30Z -> Dec 2 00:30Z),
  // but Asia/Dhaka stays on Dec 2 (05:30 -> 06:30)
  const utcDec1 = getShiftDate({
    punchTime: '2026-12-01T23:30:00Z', // Dhaka: 2026-12-02 05:30
    shiftStart: '22:00',
    shiftEnd: '06:00',
  });
  assert.strictEqual(utcDec1.localDate, '2026-12-02');
  assert.strictEqual(utcDec1.localTime, '05:30');
  assert.strictEqual(utcDec1.shiftDate, '2026-12-01');

  const utcDec2 = getShiftDate({
    punchTime: '2026-12-02T00:30:00Z', // Dhaka: 2026-12-02 06:30
    shiftStart: '22:00',
    shiftEnd: '06:00',
  });
  assert.strictEqual(utcDec2.localDate, '2026-12-02');
  assert.strictEqual(utcDec2.localTime, '06:30');
  assert.strictEqual(utcDec2.shiftDate, '2026-12-02');

  // Month boundary rollback: Dec 1 02:00 -> Nov 30
  assert.strictEqual(
    getShiftDate({
      punchTime: '2026-12-01T02:00:00+06:00',
      shiftStart: '22:00',
      shiftEnd: '06:00',
    }).shiftDate,
    '2026-11-30'
  );

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const example = getShiftDate({
  punchTime: '2026-12-02T02:00:00+06:00',
  shiftStart: '22:00',
  shiftEnd: '06:00',
});

console.log('Example output:', JSON.stringify(example));
