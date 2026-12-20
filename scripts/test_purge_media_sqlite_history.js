const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const path = require('node:path');

const repoRoot = path.resolve(__dirname, '..');
const scriptPath = path.join(__dirname, 'purge_media_sqlite_history.sh');

function runScript(args) {
  return execFileSync('bash', [scriptPath, ...args], {
    cwd: repoRoot,
    encoding: 'utf8',
  });
}

// 1. Dry-run prints the exact required commands and safety warnings
const dryRunOut = runScript(['--dry-run']);

assert.match(dryRunOut, /Dry-run\s*:\s*true/, 'Should report Dry-run: true');
assert.match(
  dryRunOut,
  /\+ git clone --mirror .+ .+-mirror-backup-\d{8}_\d{6}\.git/,
  'Should print git clone --mirror backup command outside repo'
);
assert.match(
  dryRunOut,
  /\+ git -C .+ filter-repo --force --path media\/ --path-glob \*\.sqlite3 --invert-paths/,
  'Should print git filter-repo command deleting media/ and *.sqlite3'
);
assert.match(
  dryRunOut,
  /git -C .+ count-objects -vH/,
  'Should print before/after repo size command'
);
assert.match(
  dryRunOut,
  /git -C .+ log --all --oneline -- media\//,
  'Should print verification command for media/ across all refs'
);
assert.match(
  dryRunOut,
  /git -C .+ log --all --oneline -- '\*\.sqlite3'/,
  'Should print verification command for *.sqlite3 across all refs'
);
assert.doesNotMatch(
  dryRunOut,
  /^\+ git .*push/m,
  'Must NOT execute any git push command'
);
assert.match(
  dryRunOut,
  /git push --force-with-lease origin main/,
  'Should print the post-confirmation force-with-lease command'
);
assert.match(
  dryRunOut,
  /other clones must re-clone/i,
  'Should warn that other clones must re-clone'
);

// 2. Rejects backup-dir inside the repository
assert.throws(
  () => runScript(['--dry-run', '--backup-dir', path.join(repoRoot, 'inside-backup.git')]),
  /backup directory must be outside the repository/,
  'Should reject backup directory inside repo'
);

// 3. Help flag exits cleanly
const helpOut = runScript(['--help']);
assert.match(helpOut, /Usage: purge_media_sqlite_history\.sh/, 'Should print usage help');

console.log('All node assert tests passed!');
