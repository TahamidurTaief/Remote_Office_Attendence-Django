'use strict';

const assert = require('node:assert');

function addDays(dateStr, deltaDays) {
  const [y, m, d] = dateStr.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  const yyyy = dt.getUTCFullYear();
  const mm = String(dt.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(dt.getUTCDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

function getDateRange(startDate, endDate) {
  if (startDate > endDate) return [];
  const dates = [];
  let cur = startDate;
  while (cur <= endDate) {
    dates.push(cur);
    cur = addDays(cur, 1);
  }
  return dates;
}

/**
 * Daily job runner: executes Job 1 (coverage) then Job 2 (absences) in order,
 * stopping on failure, persisting run logs, preventing duplicate runs for the
 * same completed date, and reporting missing days (past dates without coverage).
 */
function createDailyJobRunner({
  coverageJob,
  absencesJob,
  nowFn = () => new Date().toISOString(),
}) {
  const coveredDates = new Set();
  const runs = []; // history of runs
  const lastRunByDate = new Map();

  function getMissingDays(checkFromDate, today) {
    const yesterday = addDays(today, -1);
    const expectedDates = getDateRange(checkFromDate, yesterday);
    return expectedDates.filter((d) => !coveredDates.has(d));
  }

  function runForDate({ date, today, checkFromDate = date }) {
    const startedAt = nowFn();

    // Edge case: date is today or future -> do not run
    if (date >= today) {
      const record = {
        date,
        startedAt,
        endedAt: nowFn(),
        status: 'skipped',
        error: `Cannot run daily jobs for today or future date (${date} >= ${today})`,
        jobs: { coverage: 'skipped', absences: 'skipped' },
        missingDays: getMissingDays(checkFromDate, today),
        lastRun: runs[runs.length - 1] || null,
      };
      runs.push(record);
      return record;
    }

    // Edge case: same date run twice after success -> must not duplicate work
    const prev = lastRunByDate.get(date);
    if (prev && prev.status === 'ok') {
      const record = {
        date,
        startedAt,
        endedAt: nowFn(),
        status: 'already_completed',
        error: null,
        jobs: { coverage: 'skipped_duplicate', absences: 'skipped_duplicate' },
        missingDays: getMissingDays(checkFromDate, today),
      };
      runs.push(record);
      return record;
    }

    // Job 1: coverage
    try {
      coverageJob(date);
      coveredDates.add(date);
    } catch (err) {
      const record = {
        date,
        startedAt,
        endedAt: nowFn(),
        status: 'failed',
        error: err instanceof Error ? err.message : String(err),
        jobs: { coverage: 'failed', absences: 'skipped' },
        missingDays: getMissingDays(checkFromDate, today),
      };
      runs.push(record);
      lastRunByDate.set(date, record);
      return record;
    }

    // Job 2: absences (only runs if Job 1 succeeded)
    try {
      absencesJob(date);
    } catch (err) {
      const record = {
        date,
        startedAt,
        endedAt: nowFn(),
        status: 'failed',
        error: err instanceof Error ? err.message : String(err),
        jobs: { coverage: 'ok', absences: 'failed' },
        missingDays: getMissingDays(checkFromDate, today),
      };
      runs.push(record);
      lastRunByDate.set(date, record);
      return record;
    }

    const record = {
      date,
      startedAt,
      endedAt: nowFn(),
      status: 'ok',
      error: null,
      jobs: { coverage: 'ok', absences: 'ok' },
      missingDays: getMissingDays(checkFromDate, today),
    };
    runs.push(record);
    lastRunByDate.set(date, record);
    return record;
  }

  return {
    runForDate,
    getLastRun: () => runs[runs.length - 1] || null,
    getMissingDays,
    getRunHistory: () => [...runs],
  };
}

// --- Tests ---
function runTests() {
  const today = '2026-12-20';

  // Example 1: both succeed -> status ok, 0 missing days
  {
    const order = [];
    const runner = createDailyJobRunner({
      coverageJob: (d) => order.push(`coverage:${d}`),
      absencesJob: (d) => order.push(`absences:${d}`),
      nowFn: () => '2026-12-20T01:00:00+06:00',
    });

    const res = runner.runForDate({
      date: '2026-12-19',
      today,
      checkFromDate: '2026-12-19',
    });

    assert.deepStrictEqual(order, ['coverage:2026-12-19', 'absences:2026-12-19']);
    assert.strictEqual(res.status, 'ok');
    assert.strictEqual(res.error, null);
    assert.deepStrictEqual(res.missingDays, []);
    assert.strictEqual(res.startedAt, '2026-12-20T01:00:00+06:00');
    assert.strictEqual(res.endedAt, '2026-12-20T01:00:00+06:00');
  }

  // Example 2: job 1 throws -> status failed, job 2 skipped, date reported as missing
  {
    let absencesCalled = false;
    const runner = createDailyJobRunner({
      coverageJob: () => {
        throw new Error('DB timeout in coverage');
      },
      absencesJob: () => {
        absencesCalled = true;
      },
    });

    const res = runner.runForDate({
      date: '2026-12-19',
      today,
      checkFromDate: '2026-12-18',
    });

    assert.strictEqual(absencesCalled, false);
    assert.strictEqual(res.status, 'failed');
    assert.strictEqual(res.error, 'DB timeout in coverage');
    assert.deepStrictEqual(res.jobs, { coverage: 'failed', absences: 'skipped' });
    assert.deepStrictEqual(res.missingDays, ['2026-12-18', '2026-12-19']);
  }

  // Edge case: run twice same date -> must not duplicate work
  {
    let coverageCalls = 0;
    let absencesCalls = 0;
    const runner = createDailyJobRunner({
      coverageJob: () => {
        coverageCalls += 1;
      },
      absencesJob: () => {
        absencesCalls += 1;
      },
    });

    const first = runner.runForDate({ date: '2026-12-19', today });
    const second = runner.runForDate({ date: '2026-12-19', today });

    assert.strictEqual(first.status, 'ok');
    assert.strictEqual(second.status, 'already_completed');
    assert.strictEqual(coverageCalls, 1);
    assert.strictEqual(absencesCalls, 1);
  }

  // Retry after failure on same date IS allowed
  {
    let attempt = 0;
    const runner = createDailyJobRunner({
      coverageJob: () => {
        attempt += 1;
        if (attempt === 1) throw new Error('Transient error');
      },
      absencesJob: () => {},
    });

    assert.strictEqual(runner.runForDate({ date: '2026-12-19', today }).status, 'failed');
    assert.strictEqual(runner.runForDate({ date: '2026-12-19', today }).status, 'ok');
  }

  // Edge case: date today or future -> skipped, never runs jobs
  {
    let called = false;
    const runner = createDailyJobRunner({
      coverageJob: () => {
        called = true;
      },
      absencesJob: () => {
        called = true;
      },
    });

    const todayRes = runner.runForDate({ date: today, today });
    const futureRes = runner.runForDate({ date: '2026-12-21', today });

    assert.strictEqual(called, false);
    assert.strictEqual(todayRes.status, 'skipped');
    assert.strictEqual(futureRes.status, 'skipped');
  }

  console.log('All assertions passed.');
}

runTests();

// --- Example Output ---
const demoRunner = createDailyJobRunner({
  coverageJob: () => {},
  absencesJob: () => {},
  nowFn: () => '2026-12-20T01:00:05+06:00',
});

const example = demoRunner.runForDate({
  date: '2026-12-19',
  today: '2026-12-20',
  checkFromDate: '2026-12-19',
});

console.log('Example output:', JSON.stringify(example));
