'use strict';

const assert = require('node:assert');

function parseDateTimeUtcMs(dateStr, timeStr) {
  const dMatch = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateStr).trim());
  const tMatch = /^(\d{2}):(\d{2})$/.exec(String(timeStr).trim());
  if (!dMatch) throw new Error(`Invalid date: "${dateStr}"`);
  if (!tMatch) throw new Error(`Invalid time: "${timeStr}"`);

  return Date.UTC(
    Number(dMatch[1]),
    Number(dMatch[2]) - 1,
    Number(dMatch[3]),
    Number(tMatch[1]),
    Number(tMatch[2]),
    0
  );
}

function addDays(dateStr, deltaDays) {
  const [y, m, d] = dateStr.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  const yyyy = dt.getUTCFullYear();
  const mm = String(dt.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(dt.getUTCDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

function toMinutes(hhmm) {
  const [h, m] = hhmm.split(':').map(Number);
  return h * 60 + m;
}

/**
 * Decide Absent, Pending, or Review (or non-working exemption) for a day with no punch.
 *
 * Rules:
 * 1. Not-joined, holiday, or approved leave -> never Absent (returns Not Joined / Holiday / Leave).
 * 2. Compute shift end datetime (next day if end <= start) + syncGraceMinutes.
 * 3. If now < shiftEnd + syncGrace -> Pending.
 * 4. If !coverageComplete -> Review (never Absent).
 * 5. Otherwise -> Absent.
 */
function decideNoPunchStatus({
  shiftDate,
  nowDate,
  nowTime,
  shiftStart = '09:00',
  shiftEnd = '18:00',
  syncGraceMinutes = 30,
  coverageComplete = false,
  isHoliday = false,
  isApprovedLeave = false,
  isNotJoined = false,
}) {
  if (isNotJoined) {
    return { status: 'Not Joined', isAbsent: false, reason: 'not_joined' };
  }
  if (isHoliday) {
    return { status: 'Holiday', isAbsent: false, reason: 'holiday' };
  }
  if (isApprovedLeave) {
    return { status: 'Leave', isAbsent: false, reason: 'approved_leave' };
  }

  const isOvernight = toMinutes(shiftEnd) <= toMinutes(shiftStart);
  const endDate = isOvernight ? addDays(shiftDate, 1) : shiftDate;

  const shiftEndMs = parseDateTimeUtcMs(endDate, shiftEnd);
  const deadlineMs = shiftEndMs + syncGraceMinutes * 60 * 1000;
  const nowMs = parseDateTimeUtcMs(nowDate, nowTime);

  if (nowMs < deadlineMs) {
    return {
      status: 'Pending',
      isAbsent: false,
      reason: 'before_shift_end_plus_sync_grace',
    };
  }

  if (!coverageComplete) {
    return {
      status: 'Review',
      isAbsent: false,
      reason: 'coverage_incomplete',
    };
  }

  return {
    status: 'Absent',
    isAbsent: true,
    reason: 'no_punch_after_shift_and_coverage_complete',
  };
}

// --- Tests ---
function runTests() {
  // Example 1: now 08:00, shift 09:00-18:00 -> Pending
  assert.deepStrictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-20',
      nowDate: '2026-12-20',
      nowTime: '08:00',
      shiftStart: '09:00',
      shiftEnd: '18:00',
      syncGraceMinutes: 30,
      coverageComplete: false,
    }),
    { status: 'Pending', isAbsent: false, reason: 'before_shift_end_plus_sync_grace' }
  );

  // Example 2: yesterday, coverage complete, no punch -> Absent
  assert.deepStrictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '08:00',
      shiftStart: '09:00',
      shiftEnd: '18:00',
      syncGraceMinutes: 30,
      coverageComplete: true,
    }),
    {
      status: 'Absent',
      isAbsent: true,
      reason: 'no_punch_after_shift_and_coverage_complete',
    }
  );

  // Edge case: overnight shift (22:00-06:00) from yesterday still running at 03:00 today -> Pending
  assert.strictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '03:00',
      shiftStart: '22:00',
      shiftEnd: '06:00',
      syncGraceMinutes: 30,
      coverageComplete: false,
    }).status,
    'Pending'
  );

  // Overnight shift within sync grace (06:15 < 06:00 + 30m) -> still Pending
  assert.strictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '06:15',
      shiftStart: '22:00',
      shiftEnd: '06:00',
      syncGraceMinutes: 30,
      coverageComplete: true,
    }).status,
    'Pending'
  );

  // Overnight shift at exact deadline (06:30) with coverageComplete -> Absent
  assert.strictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '06:30',
      shiftStart: '22:00',
      shiftEnd: '06:00',
      syncGraceMinutes: 30,
      coverageComplete: true,
    }).status,
    'Absent'
  );

  // Edge case: coverage missing for yesterday -> Review, never Absent
  assert.deepStrictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '08:00',
      shiftStart: '09:00',
      shiftEnd: '18:00',
      syncGraceMinutes: 30,
      coverageComplete: false,
    }),
    { status: 'Review', isAbsent: false, reason: 'coverage_incomplete' }
  );

  // Holiday, approved leave, not-joined -> never Absent (even with coverageComplete: true)
  assert.strictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '08:00',
      coverageComplete: true,
      isHoliday: true,
    }).isAbsent,
    false
  );
  assert.strictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '08:00',
      coverageComplete: true,
      isApprovedLeave: true,
    }).isAbsent,
    false
  );
  assert.strictEqual(
    decideNoPunchStatus({
      shiftDate: '2026-12-19',
      nowDate: '2026-12-20',
      nowTime: '08:00',
      coverageComplete: true,
      isNotJoined: true,
    }).isAbsent,
    false
  );

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const example = decideNoPunchStatus({
  shiftDate: '2026-12-19',
  nowDate: '2026-12-20',
  nowTime: '03:00',
  shiftStart: '22:00',
  shiftEnd: '06:00',
  syncGraceMinutes: 30,
  coverageComplete: false,
});

console.log('Example output:', JSON.stringify(example));
