'use strict';

const assert = require('node:assert');

const DEFAULT_THRESHOLD_SECONDS = 600;

/**
 * Parse an ISO-8601 timestamp string or Date into epoch milliseconds.
 */
function parseTimestampMs(value, label) {
  const dt = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(dt.getTime())) {
    throw new Error(`Invalid ${label}: "${value}"`);
  }
  return dt.getTime();
}

/**
 * Flag a punch when phone (client) time and server time differ too much.
 *
 * Rules:
 * - Threshold in seconds, default 600.
 * - Gap = absolute difference in seconds.
 * - Flagged when gap > thresholdSeconds; both times are kept untouched.
 * - Missing clientTime (online punch) is not flagged (gapSeconds: null).
 * - hrApproved = true clears the flag (flagged: false) while keeping gapSeconds.
 */
function evaluateClockSkew({
  clientTime = null,
  serverTime,
  thresholdSeconds = DEFAULT_THRESHOLD_SECONDS,
  hrApproved = false,
}) {
  if (serverTime == null || (typeof serverTime === 'string' && serverTime.trim() === '')) {
    throw new Error('serverTime is required.');
  }
  if (typeof thresholdSeconds !== 'number' || thresholdSeconds < 0) {
    throw new Error(`Invalid thresholdSeconds: ${thresholdSeconds}`);
  }

  const serverMs = parseTimestampMs(serverTime, 'serverTime');
  const hasClientTime =
    clientTime != null && !(typeof clientTime === 'string' && clientTime.trim() === '');

  if (!hasClientTime) {
    return {
      flagged: false,
      exceedsThreshold: false,
      hrApproved: Boolean(hrApproved),
      isOnlinePunch: true,
      gapSeconds: null,
      thresholdSeconds,
      clientTime: null,
      serverTime,
    };
  }

  const clientMs = parseTimestampMs(clientTime, 'clientTime');
  const gapSeconds = Math.round(Math.abs(serverMs - clientMs) / 1000);
  const exceedsThreshold = gapSeconds > thresholdSeconds;
  const flagged = exceedsThreshold && !hrApproved;

  return {
    flagged,
    exceedsThreshold,
    hrApproved: Boolean(hrApproved),
    isOnlinePunch: false,
    gapSeconds,
    thresholdSeconds,
    clientTime,
    serverTime,
  };
}

// --- Tests ---
function runTests() {
  // Example 1: client 09:00, server 09:40 -> flagged, gap 2400s
  const ex1 = evaluateClockSkew({
    clientTime: '2026-12-20T09:00:00+06:00',
    serverTime: '2026-12-20T09:40:00+06:00',
  });
  assert.strictEqual(ex1.flagged, true);
  assert.strictEqual(ex1.gapSeconds, 2400);
  assert.strictEqual(ex1.clientTime, '2026-12-20T09:00:00+06:00');
  assert.strictEqual(ex1.serverTime, '2026-12-20T09:40:00+06:00');

  // Phone ahead of server by 40m -> absolute difference still 2400s, flagged
  const ahead = evaluateClockSkew({
    clientTime: '2026-12-20T09:40:00+06:00',
    serverTime: '2026-12-20T09:00:00+06:00',
  });
  assert.strictEqual(ahead.flagged, true);
  assert.strictEqual(ahead.gapSeconds, 2400);

  // Example 2: client 09:00, server 09:05 -> ok (300s <= 600s)
  const ex2 = evaluateClockSkew({
    clientTime: '2026-12-20T09:00:00+06:00',
    serverTime: '2026-12-20T09:05:00+06:00',
  });
  assert.strictEqual(ex2.flagged, false);
  assert.strictEqual(ex2.gapSeconds, 300);

  // Edge case: gap exactly equals threshold (600s) -> NOT flagged
  const exact = evaluateClockSkew({
    clientTime: '2026-12-20T09:00:00+06:00',
    serverTime: '2026-12-20T09:10:00+06:00',
    thresholdSeconds: 600,
  });
  assert.strictEqual(exact.gapSeconds, 600);
  assert.strictEqual(exact.exceedsThreshold, false);
  assert.strictEqual(exact.flagged, false);

  // 1 second above threshold (601s) -> flagged
  const overByOne = evaluateClockSkew({
    clientTime: '2026-12-20T09:00:00+06:00',
    serverTime: '2026-12-20T09:10:01+06:00',
    thresholdSeconds: 600,
  });
  assert.strictEqual(overByOne.gapSeconds, 601);
  assert.strictEqual(overByOne.flagged, true);

  // HR approval clears the flag while keeping gapSeconds and both times
  const approved = evaluateClockSkew({
    clientTime: '2026-12-20T09:00:00+06:00',
    serverTime: '2026-12-20T09:40:00+06:00',
    hrApproved: true,
  });
  assert.strictEqual(approved.flagged, false);
  assert.strictEqual(approved.exceedsThreshold, true);
  assert.strictEqual(approved.gapSeconds, 2400);
  assert.strictEqual(approved.hrApproved, true);

  // Edge case: client time missing (online punch) -> ok, not flagged
  const online = evaluateClockSkew({
    clientTime: null,
    serverTime: '2026-12-20T09:40:00+06:00',
  });
  assert.deepStrictEqual(online, {
    flagged: false,
    exceedsThreshold: false,
    hrApproved: false,
    isOnlinePunch: true,
    gapSeconds: null,
    thresholdSeconds: 600,
    clientTime: null,
    serverTime: '2026-12-20T09:40:00+06:00',
  });

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const example = evaluateClockSkew({
  clientTime: '2026-12-20T09:00:00+06:00',
  serverTime: '2026-12-20T09:40:00+06:00',
});

console.log('Example output:', JSON.stringify(example));
