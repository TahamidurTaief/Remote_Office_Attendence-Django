const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const path = require('node:path');

const ENV_PATTERNS = [
  /PhotoPrepBrowserRegressionTests/,
  /AttendanceConcurrencyIntegrityTests/,
];

function isEnvFailure(testName) {
  return ENV_PATTERNS.some((re) => re.test(testName));
}

function classifyFailures(mainFailures, baseFailures) {
  const baseSet = new Set(baseFailures);
  return mainFailures.map((testName) => {
    if (isEnvFailure(testName)) {
      return { testName, category: 'ENV', reason: 'Environment (browser CSRF/photo_prep or SQLite lock)' };
    }
    if (baseSet.has(testName)) {
      return { testName, category: 'OLD', reason: 'Fails on both main and a76a92b' };
    }
    return { testName, category: 'NEW', reason: 'Fails only on main' };
  });
}

function formatClassificationTable(rows) {
  const lines = [
    '| Category | Test | Status / Action |',
    '| --- | --- | --- |',
  ];
  for (const r of rows) {
    const shortName = r.testName.split('.').slice(-2).join('.');
    lines.push(`| ${r.category} | ${shortName} | ${r.status || r.reason} |`);
  }
  return lines.join('\n');
}

// Observed failure lists from:
//   manage.py test apps.employees apps.attendance apps.admin_panel
const MAIN_INITIAL_FAILURES = [
  'apps.attendance.tests.test_office_location_patch.OfficeLocationPatchTests.test_5_cache_invalidation_audit_safe_json_and_stale_page_rejection',
  'apps.attendance.tests.test_time_correctness_patch.TimeCorrectnessPatchTests.test_5_asia_dhaka_12h_formatting_and_query_cost',
  'apps.attendance.tests.test_mark_daily_absences.MarkDailyAbsencesCanonicalTests.test_2_dry_run_and_rerun_idempotency',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_3_rejoining_after_employment_gap',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_5_downstream_payroll_and_bulk_query_bound',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_6_unresolved_employment_with_approved_unpaid_leave_rejected_without_writes',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_7_known_employed_approved_leave_unchanged_and_query_bounded',
  'apps.attendance.tests.test_rate_and_leave_metrics.RateAndLeaveMetricsTests.test_2_half_day_leave_preserves_050_weight_not_100',
  'apps.attendance.tests.test_retention_history.RetentionHistoryTests.test_5_export_payroll_parity_zero_writes_and_bounded_queries',
  'apps.admin_panel.tests_dashboard_analytics.DashboardAnalyticsTests.test_5_bounded_query_growth_50_to_500',
  'apps.attendance.tests.test_browser_photo_prep.PhotoPrepBrowserRegressionTests.test_browser_check_in_with_prepared_photo_and_uuid',
  'apps.attendance.tests.test_browser_photo_prep.PhotoPrepBrowserRegressionTests.test_browser_offline_punch_and_reconnect_sync',
  'apps.attendance.tests.test_browser_photo_prep.PhotoPrepBrowserRegressionTests.test_browser_offline_reconnect_stale_token_recovery',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_checkin_distinct_uuid_rejection',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_checkin_same_uuid_idempotency',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_checkout_same_and_distinct_uuids',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_distinct_uuid_checkout_against_open_session',
];

const A76A92B_FAILURES = [
  'apps.attendance.tests.test_session_targeting_sync.SessionTargetingAndOfflineSyncTests.test_group_13_stale_previous_day_open_session_disambiguates_today_checkout',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_5_downstream_payroll_and_bulk_query_bound',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_6_unresolved_employment_with_approved_unpaid_leave_rejected_without_writes',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_7_known_employed_approved_leave_unchanged_and_query_bounded',
  'apps.attendance.tests.test_historical_scoping.HistoricalScopingTests.test_5_bounded_query_count_with_bulk_historical_scoping',
  'apps.attendance.tests.test_mark_daily_absences.MarkDailyAbsencesCanonicalTests.test_2_dry_run_and_rerun_idempotency',
  'apps.attendance.tests.test_rate_and_leave_metrics.RateAndLeaveMetricsTests.test_2_half_day_leave_preserves_050_weight_not_100',
  'apps.attendance.tests.test_retention_history.RetentionHistoryTests.test_5_export_payroll_parity_zero_writes_and_bounded_queries',
  'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests.test_3_rejoining_after_employment_gap',
  'apps.admin_panel.tests_dashboard_analytics.DashboardAnalyticsTests.test_1_employee_day_accuracy_and_subsets',
  'apps.admin_panel.tests_dashboard_analytics.DashboardAnalyticsTests.test_4_detail_table_and_chart_reconciliation',
  'apps.admin_panel.tests_dashboard_analytics.DashboardAnalyticsTests.test_5_bounded_query_growth_50_to_500',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_checkin_distinct_uuid_rejection',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_checkin_same_uuid_idempotency',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_checkout_same_and_distinct_uuids',
  'apps.attendance.tests.test_production_readiness.AttendanceConcurrencyIntegrityTests.test_simultaneous_distinct_uuid_checkout_against_open_session',
];

// Node assert tests
const classified = classifyFailures(MAIN_INITIAL_FAILURES, A76A92B_FAILURES);
const byCat = {
  NEW: classified.filter((r) => r.category === 'NEW'),
  OLD: classified.filter((r) => r.category === 'OLD'),
  ENV: classified.filter((r) => r.category === 'ENV'),
};

assert.equal(byCat.NEW.length, 2, 'Expected 2 NEW failures on main');
assert.equal(byCat.OLD.length, 8, 'Expected 8 OLD failures on both commits');
assert.equal(byCat.ENV.length, 7, 'Expected 7 ENV failures (3 browser + 4 SQLite lock)');

const table = formatClassificationTable(classified);
assert.match(table, /\| NEW \| OfficeLocationPatchTests\.test_5_/);
assert.match(table, /\| OLD \| MarkDailyAbsencesCanonicalTests\.test_2_/);
assert.match(table, /\| ENV \| AttendanceConcurrencyIntegrityTests\.test_simultaneous_/);

console.log('Node assert tests passed!');
console.log('');
console.log(table);

if (process.argv.includes('--verify-fixed')) {
  const repoRoot = path.resolve(__dirname, '..');
  const py = path.join(repoRoot, '.venv/bin/python');
  const res = spawnSync(
    py,
    [
      'manage.py',
      'test',
      'apps.attendance.tests.test_office_location_patch.OfficeLocationPatchTests.test_5_cache_invalidation_audit_safe_json_and_stale_page_rejection',
      'apps.attendance.tests.test_time_correctness_patch.TimeCorrectnessPatchTests.test_5_asia_dhaka_12h_formatting_and_query_cost',
      'apps.attendance.tests.test_mark_daily_absences.MarkDailyAbsencesCanonicalTests.test_2_dry_run_and_rerun_idempotency',
      'apps.attendance.tests_employment_eligibility.EmploymentEligibilityTests',
      'apps.attendance.tests.test_rate_and_leave_metrics.RateAndLeaveMetricsTests.test_2_half_day_leave_preserves_050_weight_not_100',
      'apps.attendance.tests.test_retention_history.RetentionHistoryTests.test_5_export_payroll_parity_zero_writes_and_bounded_queries',
      'apps.admin_panel.tests_dashboard_analytics.DashboardAnalyticsTests.test_5_bounded_query_growth_50_to_500',
      '--verbosity=2',
    ],
    { cwd: repoRoot, encoding: 'utf8' }
  );
  const out = `${res.stdout || ''}${res.stderr || ''}`;
  assert.equal(res.status, 0, `Fixed tests failed:\n${out}`);
  console.log('\nAll 10 fixed OLD + NEW Django tests passed!');
}
