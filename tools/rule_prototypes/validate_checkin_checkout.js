'use strict';

const assert = require('node:assert');

const MAX_SPAN_MS = 24 * 60 * 60 * 1000;

/**
 * Parse "YYYY-MM-DD HH:MM" (or "YYYY-MM-DDTHH:MM[:SS]") in UTC so local DST
 * never distorts elapsed hours, while keeping the exact input string intact.
 */
function parseExactDateTimeMs(value) {
  if (typeof value !== 'string') {
    return { ok: false, error: `Invalid datetime type: ${typeof value}` };
  }
  const trimmed = value.trim();
  const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?$/.exec(trimmed);
  if (!match) {
    return { ok: false, error: `Invalid datetime format: "${value}"` };
  }

  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = match[6] ? Number(match[6]) : 0;

  const ms = Date.UTC(year, month - 1, day, hour, minute, second);
  const check = new Date(ms);

  if (
    check.getUTCFullYear() !== year ||
    check.getUTCMonth() !== month - 1 ||
    check.getUTCDate() !== day ||
    check.getUTCHours() !== hour ||
    check.getUTCMinutes() !== minute ||
    check.getUTCSeconds() !== second
  ) {
    return { ok: false, error: `Non-existent calendar datetime: "${value}"` };
  }

  return { ok: true, ms, exact: trimmed };
}

function roundTo2Decimals(num) {
  return Math.round((num + Number.EPSILON) * 100) / 100;
}

/**
 * Validate an admin-edited check-in/check-out pair and compute hours.
 *
 * Rules:
 * - Keep exact datetimes given, never mutate dates.
 * - Missing newCheckOut (null/undefined/"") -> valid open session (hours: null).
 * - Checkout must be strictly after check-in.
 * - Maximum span is 24 hours (inclusive).
 * - Hours rounded to 2 decimals.
 * - Returns oldCheckOut and newCheckOut for audit logging.
 */
function validateEditedSession({
  checkIn,
  newCheckOut = null,
  oldCheckOut = null,
}) {
  const parsedIn = parseExactDateTimeMs(checkIn);
  if (!parsedIn.ok) {
    return {
      valid: false,
      error: parsedIn.error,
      checkIn,
      newCheckOut,
      hours: null,
      audit: { oldCheckOut, newCheckOut },
    };
  }

  const normalizedOldOut =
    typeof oldCheckOut === 'string' && oldCheckOut.trim() === ''
      ? null
      : oldCheckOut ?? null;

  const isMissingNewOut =
    newCheckOut == null ||
    (typeof newCheckOut === 'string' && newCheckOut.trim() === '');

  if (isMissingNewOut) {
    return {
      valid: true,
      isOpenSession: true,
      checkIn: parsedIn.exact,
      newCheckOut: null,
      hours: null,
      hoursFormatted: null,
      audit: {
        oldCheckOut: normalizedOldOut,
        newCheckOut: null,
      },
    };
  }

  const parsedOut = parseExactDateTimeMs(newCheckOut);
  if (!parsedOut.ok) {
    return {
      valid: false,
      error: parsedOut.error,
      checkIn: parsedIn.exact,
      newCheckOut,
      hours: null,
      audit: { oldCheckOut: normalizedOldOut, newCheckOut },
    };
  }

  const diffMs = parsedOut.ms - parsedIn.ms;
  if (diffMs <= 0) {
    return {
      valid: false,
      error: 'Check-out must be after check-in.',
      checkIn: parsedIn.exact,
      newCheckOut: parsedOut.exact,
      hours: null,
      audit: { oldCheckOut: normalizedOldOut, newCheckOut: parsedOut.exact },
    };
  }

  if (diffMs > MAX_SPAN_MS) {
    return {
      valid: false,
      error: 'Session span exceeds maximum of 24 hours.',
      checkIn: parsedIn.exact,
      newCheckOut: parsedOut.exact,
      hours: null,
      audit: { oldCheckOut: normalizedOldOut, newCheckOut: parsedOut.exact },
    };
  }

  const hours = roundTo2Decimals(diffMs / (60 * 60 * 1000));

  return {
    valid: true,
    isOpenSession: false,
    checkIn: parsedIn.exact,
    newCheckOut: parsedOut.exact,
    hours,
    hoursFormatted: hours.toFixed(2),
    audit: {
      oldCheckOut: normalizedOldOut,
      newCheckOut: parsedOut.exact,
    },
  };
}

// --- Tests ---
function runTests() {
  // Example 1: Night guard 2026-12-01 22:00 -> 2026-12-02 02:00 => 4.00h, valid
  assert.deepStrictEqual(
    validateEditedSession({
      checkIn: '2026-12-01 22:00',
      oldCheckOut: '2026-12-02 01:00',
      newCheckOut: '2026-12-02 02:00',
    }),
    {
      valid: true,
      isOpenSession: false,
      checkIn: '2026-12-01 22:00',
      newCheckOut: '2026-12-02 02:00',
      hours: 4,
      hoursFormatted: '4.00',
      audit: {
        oldCheckOut: '2026-12-02 01:00',
        newCheckOut: '2026-12-02 02:00',
      },
    }
  );

  // Example 2: 09:00 -> 08:00 same day => error (never auto-bump date)
  const reversed = validateEditedSession({
    checkIn: '2026-12-01 09:00',
    oldCheckOut: '2026-12-01 17:00',
    newCheckOut: '2026-12-01 08:00',
  });
  assert.strictEqual(reversed.valid, false);
  assert.strictEqual(reversed.newCheckOut, '2026-12-01 08:00');
  assert.deepStrictEqual(reversed.audit, {
    oldCheckOut: '2026-12-01 17:00',
    newCheckOut: '2026-12-01 08:00',
  });

  // Equal check-in and check-out -> error
  assert.strictEqual(
    validateEditedSession({
      checkIn: '2026-12-01 09:00',
      newCheckOut: '2026-12-01 09:00',
    }).valid,
    false
  );

  // Edge case: exactly 24h -> valid
  const exact24 = validateEditedSession({
    checkIn: '2026-12-01 09:00',
    newCheckOut: '2026-12-02 09:00',
  });
  assert.strictEqual(exact24.valid, true);
  assert.strictEqual(exact24.hours, 24);
  assert.strictEqual(exact24.hoursFormatted, '24.00');

  // Over 24h (24h 01m) -> error
  assert.strictEqual(
    validateEditedSession({
      checkIn: '2026-12-01 09:00',
      newCheckOut: '2026-12-02 09:01',
    }).valid,
    false
  );

  // Edge case: checkout missing (open session) -> valid, hours: null
  assert.deepStrictEqual(
    validateEditedSession({
      checkIn: '2026-12-01 22:00',
      oldCheckOut: '2026-12-02 02:00',
      newCheckOut: null,
    }),
    {
      valid: true,
      isOpenSession: true,
      checkIn: '2026-12-01 22:00',
      newCheckOut: null,
      hours: null,
      hoursFormatted: null,
      audit: {
        oldCheckOut: '2026-12-02 02:00',
        newCheckOut: null,
      },
    }
  );

  // Rounding to 2 decimals (1h 20m = 1.33h)
  const fractional = validateEditedSession({
    checkIn: '2026-12-01 09:00',
    newCheckOut: '2026-12-01 10:20',
  });
  assert.strictEqual(fractional.hours, 1.33);
  assert.strictEqual(fractional.hoursFormatted, '1.33');

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const example = validateEditedSession({
  checkIn: '2026-12-01 22:00',
  oldCheckOut: '2026-12-02 01:30',
  newCheckOut: '2026-12-02 02:00',
});

console.log('Example output:', JSON.stringify(example));
