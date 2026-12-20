const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const repoRoot = path.resolve(__dirname, '..');
const middlewareSrc = fs.readFileSync(path.join(repoRoot, 'apps/accounts/middleware.py'), 'utf8');
const backendsSrc = fs.readFileSync(path.join(repoRoot, 'apps/accounts/backends.py'), 'utf8');

// 1. Structural assertions on middleware & backend
assert.doesNotMatch(
  middlewareSrc,
  /not request\.user\.is_superuser/,
  'SuspendedEmployeeMiddleware must not skip superusers'
);
assert.match(
  middlewareSrc,
  /_suspended_emp_cache/,
  'SuspendedEmployeeMiddleware must cache employee lookup per request'
);
assert.match(
  backendsSrc,
  /def get_user[\s\S]*select_related\(\s*'employee_master',\s*'employee_profile__master_employee'/,
  'PhoneOrEmailBackend.get_user must select_related employee_master and employee_profile__master_employee'
);

// 2. Real Django tests: suspended superuser, query count, media_access test_5, and export test_5
const djangoPython = path.join(repoRoot, '.venv/bin/python');
const res = spawnSync(
  djangoPython,
  [
    'manage.py',
    'test',
    'apps.accounts.tests_suspended_superuser',
    'apps.employees.tests_media_access.PrivateMediaAccessTests.test_5_public_assets_remain_accessible',
    'apps.attendance.tests_report_consistency.ReportConsistencyTests.test_5_scope_and_bounded_export_queries',
    'apps.admin_panel.tests_export_dispatch',
    '--verbosity=2',
  ],
  { cwd: repoRoot, encoding: 'utf8' }
);
const output = `${res.stdout || ''}${res.stderr || ''}`;
assert.equal(res.status, 0, `Django tests failed:\n${output}`);

assert.match(output, /Ran \d+ tests/, 'Expected Django tests to run');
assert.match(output, /\bOK\b/, 'Expected Django test suite to pass');

console.log('Node assert + Django verification passed!');
console.log(output.trim());
