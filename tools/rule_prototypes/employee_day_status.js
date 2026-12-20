'use strict';

const assert = require('node:assert');

/**
 * Parse "HH:MM" (24-hour) into minutes since midnight.
 */
function toMinutes(hhmm) {
  if (typeof hhmm !== 'string') {
    throw new Error(`Expected HH:MM string, got: ${typeof hhmm}`);
  }
  const match = /^(\d{2}):(\d{2})$/.exec(hhmm.trim());
  if (!match) {
    throw new Error(`Invalid time format (expected HH:MM): "${hhmm}"`);
  }
  const hours = Number(match[1]);
  const minutes = Number(match[2]);
  if (hours < 0 || hours > 23 || minutes < 0 || minutes > 59) {
    throw new Error(`Time out of range: "${hhmm}"`);
  }
  return hours * 60 + minutes;
}

/**
 * Check if an ISO date (YYYY-MM-DD) falls within any approved leave range [start, end] inclusive.
 */
function isOnApprovedLeave(date, approvedLeaves = []) {
  return approvedLeaves.some((leave) => {
    if (typeof leave === 'string') return leave === date;
    return date >= leave.start && date <= leave.end;
  });
}

/**
 * Decide one status for an employee on one date.
 *
 * Precedence order:
 *   future -> not-joined -> attendance -> holiday -> leave -> pending-shift -> absent
 */
function getEmployeeDayStatus({
  date,
  today,
  joinedDate,
  isHoliday = false,
  sessions = [], // [{ in: '09:20', out: '17:00' }, ...]
  approvedLeaves = [], // [{ start: '2026-12-17', end: '2026-12-19' }] or ['2026-12-17']
  shiftStart = '09:00',
  shiftEnd = '18:00',
  graceMinutes = 15,
  nowTime = '23:59', // current HH:MM when date === today
}) {
  // 1. future
  if (today && date > today) {
    return {
      status: 'future',
      tag: null,
      presentCount: 0,
      lateCount: 0,
      leaveCount: 0,
    };
  }

  // 2. not-joined
  if (joinedDate && date < joinedDate) {
    return {
      status: 'not-joined',
      tag: null,
      presentCount: 0,
      lateCount: 0,
      leaveCount: 0,
    };
  }

  // 3. attendance (many sessions count as 1 present day; use earliest punch-in)
  const validIns = sessions
    .filter((s) => s && typeof s.in === 'string' && s.in.trim() !== '')
    .map((s) => toMinutes(s.in));

  if (validIns.length > 0) {
    if (isHoliday) {
      return {
        status: 'present',
        tag: 'Worked on Holiday',
        presentCount: 1,
        lateCount: 0,
        leaveCount: 0,
      };
    }

    const earliestIn = Math.min(...validIns);
    const lateThreshold = toMinutes(shiftStart) + graceMinutes;
    const isLate = earliestIn > lateThreshold;

    return {
      status: isLate ? 'late' : 'present',
      tag: isLate ? 'Late' : 'On Time',
      presentCount: 1,
      lateCount: isLate ? 1 : 0,
      leaveCount: 0,
    };
  }

  // 4. holiday (beats leave; leave on a holiday is Holiday, not counted as leave)
  if (isHoliday) {
    return {
      status: 'holiday',
      tag: null,
      presentCount: 0,
      lateCount: 0,
      leaveCount: 0,
    };
  }

  // 5. leave
  if (isOnApprovedLeave(date, approvedLeaves)) {
    return {
      status: 'leave',
      tag: null,
      presentCount: 0,
      lateCount: 0,
      leaveCount: 1,
    };
  }

  // 6. pending-shift (only on today while shift has not ended)
  if (today && date === today && toMinutes(nowTime) < toMinutes(shiftEnd)) {
    return {
      status: 'pending-shift',
      tag: null,
      presentCount: 0,
      lateCount: 0,
      leaveCount: 0,
    };
  }

  // 7. absent
  return {
    status: 'absent',
    tag: null,
    presentCount: 0,
    lateCount: 0,
    leaveCount: 0,
  };
}

// --- Tests ---
function runTests() {
  const today = '2026-12-20';

  // Example 1: Thu, in 09:20, grace 15, start 09:00 -> Late
  assert.deepStrictEqual(
    getEmployeeDayStatus({
      date: '2026-12-17',
      today,
      joinedDate: '2026-01-01',
      isHoliday: false,
      sessions: [{ in: '09:20', out: '17:00' }],
      shiftStart: '09:00',
      graceMinutes: 15,
    }),
    { status: 'late', tag: 'Late', presentCount: 1, lateCount: 1, leaveCount: 0 }
  );

  // Within grace (09:15 <= 09:00 + 15) -> On Time
  assert.strictEqual(
    getEmployeeDayStatus({
      date: '2026-12-17',
      today,
      joinedDate: '2026-01-01',
      sessions: [{ in: '09:15', out: '17:00' }],
      shiftStart: '09:00',
      graceMinutes: 15,
    }).status,
    'present'
  );

  // Real life: employee works Friday 10:30, Friday is off -> "Worked on Holiday", late count 0
  assert.deepStrictEqual(
    getEmployeeDayStatus({
      date: '2026-12-18',
      today,
      joinedDate: '2026-01-01',
      isHoliday: true,
      sessions: [{ in: '10:30', out: '14:00' }],
      shiftStart: '09:00',
      graceMinutes: 15,
    }),
    {
      status: 'present',
      tag: 'Worked on Holiday',
      presentCount: 1,
      lateCount: 0,
      leaveCount: 0,
    }
  );

  // Example 2: Fri off, leave approved, no punch -> Holiday (leaveCount 0)
  assert.deepStrictEqual(
    getEmployeeDayStatus({
      date: '2026-12-18',
      today,
      joinedDate: '2026-01-01',
      isHoliday: true,
      sessions: [],
      approvedLeaves: [{ start: '2026-12-17', end: '2026-12-19' }],
    }),
    { status: 'holiday', tag: null, presentCount: 0, lateCount: 0, leaveCount: 0 }
  );

  // Edge case: Leave covers Thu-Sat (Fri is holiday) -> Thu=leave, Fri=holiday, Sat=leave
  const leaves = [{ start: '2026-12-17', end: '2026-12-19' }];
  assert.strictEqual(
    getEmployeeDayStatus({ date: '2026-12-17', today, joinedDate: '2026-01-01', isHoliday: false, approvedLeaves: leaves }).leaveCount,
    1
  );
  assert.strictEqual(
    getEmployeeDayStatus({ date: '2026-12-18', today, joinedDate: '2026-01-01', isHoliday: true, approvedLeaves: leaves }).status,
    'holiday'
  );
  assert.strictEqual(
    getEmployeeDayStatus({ date: '2026-12-19', today, joinedDate: '2026-01-01', isHoliday: false, approvedLeaves: leaves }).status,
    'leave'
  );

  // Many sessions in one day count as 1 present day, using earliest punch-in
  assert.deepStrictEqual(
    getEmployeeDayStatus({
      date: '2026-12-17',
      today,
      joinedDate: '2026-01-01',
      sessions: [
        { in: '09:05', out: '12:00' },
        { in: '13:00', out: '17:30' },
      ],
      shiftStart: '09:00',
      graceMinutes: 15,
    }),
    { status: 'present', tag: 'On Time', presentCount: 1, lateCount: 0, leaveCount: 0 }
  );

  // Edge case: Joined date is tomorrow
  // On today -> not-joined; on tomorrow -> future (future comes before not-joined)
  assert.strictEqual(
    getEmployeeDayStatus({ date: today, today, joinedDate: '2026-12-21' }).status,
    'not-joined'
  );
  assert.strictEqual(
    getEmployeeDayStatus({ date: '2026-12-21', today, joinedDate: '2026-12-21' }).status,
    'future'
  );

  // Pending-shift on today before shiftEnd, absent after shiftEnd or on past dates
  assert.strictEqual(
    getEmployeeDayStatus({ date: today, today, joinedDate: '2026-01-01', nowTime: '10:00', shiftEnd: '18:00' }).status,
    'pending-shift'
  );
  assert.strictEqual(
    getEmployeeDayStatus({ date: today, today, joinedDate: '2026-01-01', nowTime: '18:00', shiftEnd: '18:00' }).status,
    'absent'
  );

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const example = getEmployeeDayStatus({
  date: '2026-12-18',
  today: '2026-12-20',
  joinedDate: '2026-01-01',
  isHoliday: true,
  sessions: [{ in: '10:30', out: '15:00' }],
});

console.log('Example output:', JSON.stringify({
  date: '2026-12-18',
  ...example,
}));
