"""Fail when a tracked file is, or contains, a credential or a database copy.

    python scripts/check_secrets.py            # every tracked file
    python scripts/check_secrets.py --staged   # only what is about to be committed

Findings name the file, line and rule. The matched value is never printed.
A deliberate placeholder can be accepted with a trailing "secret-scan: allow" comment on the same line.
"""
import math
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FORBIDDEN_PATHS = [
    (re.compile(r'(^|/)\.env(\.(?!example$)[^/]+)?$'), 'environment file'),
    (re.compile(r'\.(sqlite3?|db)(-shm|-wal|-journal)?$', re.I), 'database file'),
    (re.compile(r'\.(keystore|jks|p12|pfx|pem|key)$', re.I), 'private key or keystore'),
    (re.compile(r'\.(dump|bak|backup|sql\.gz)$', re.I), 'database dump'),
    (re.compile(r'^backups/(files|pre_seed|staging)/'), 'backup output'),
    (re.compile(r'^(media|tmp)/'), 'upload or runtime file'),
    (re.compile(r'(service[_-]?account|client[_-]?secret|credentials)[^/]*\.json$', re.I), 'cloud credentials'),
]

CONTENT_RULES = [
    (re.compile(r'-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----\s*(?:\\n)?[A-Za-z0-9+/=]{20,}'), 'private key'),
    (re.compile(r'\bAIza[0-9A-Za-z_-]{35}\b'), 'Google API key'),
    (re.compile(r'\bsk-[A-Za-z0-9_-]{32,}\b'), 'AI provider key'),
    (re.compile(r'\b(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{40,}'), 'GitHub token'),
    (re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b'), 'AWS access key'),
    (re.compile(r'\bxox[abpr]-[A-Za-z0-9-]{20,}'), 'Slack token'),
    (re.compile(r'\bSG\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}'), 'SendGrid key'),
]
DATABASE_URL = re.compile(r'\b(?:postgres(?:ql)?|mysql|redis)://[^:@/\s\'"]*:([^@\s\'"]+)@([^:/\s\'"]+)')
ASSIGNMENT = re.compile(
    r'''(?i)[\w-]*(?:secret|api[_-]?key|private[_-]?key|passw(?:or)?d|token|credential)[\w-]*["']?\s*[:=]\s*["']?([A-Za-z0-9+/_=\-]{24,})''')
PLACEHOLDER = re.compile(r'(?i)change[_-]?me|replace|example|placeholder|your[_-]|insecure|only|test|dummy|fake|stale|xxxx|password|pw\d+|\bpw\b|\bpass\b')
ALLOW = 'secret-scan: allow'

BINARY = re.compile(r'\.(png|jpe?g|webp|gif|ico|woff2?|ttf|otf|apk|aab|jar|pdf|xlsx?|zip|mp3|wav)$', re.I)
# Bundled third-party code and dependency lock files are full of hashes.
SKIP_CONTENT = re.compile(r'(\.min\.(js|css)$|^static/(vendor|css/dist)/|(^|/)(uv\.lock|skills-lock\.json|package-lock\.json)$)')
MAX_BYTES = 2_000_000


def entropy(text):
    return -sum(p * math.log2(p) for p in (text.count(c) / len(text) for c in set(text)))


def looks_random(value):
    """Random keys mix digits and letters; identifiers such as csrf_token_from_cookie do not."""
    return (sum(c.isdigit() for c in value) >= 4 and any(c.isalpha() for c in value)
            and entropy(value) >= 3.6 and not PLACEHOLDER.search(value))


def scan_path(path):
    return [(0, reason) for pattern, reason in FORBIDDEN_PATHS if pattern.search(path)]


def scan_text(text):
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        if ALLOW in line:
            continue
        found += [(number, reason) for pattern, reason in CONTENT_RULES if pattern.search(line)]
        for password, host in DATABASE_URL.findall(line):
            if host not in ('localhost', '127.0.0.1', 'host', 'db_host') and not PLACEHOLDER.search(password):
                found.append((number, 'database URL with a password'))
        if any(looks_random(value) for value in ASSIGNMENT.findall(line)):
            found.append((number, 'high-entropy value assigned to a secret name'))
    return found


def _git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True, check=True).stdout


def scan_repository(staged=False):
    command = ('diff', '--cached', '--name-only', '--diff-filter=ACMR', '-z') if staged else ('ls-files', '-z')
    findings = []
    for path in filter(None, _git(*command).decode('utf-8').split('\0')):
        findings += [(path, *hit) for hit in scan_path(path)]
        if BINARY.search(path) or SKIP_CONTENT.search(path):
            continue
        try:
            if staged:
                raw = _git('show', f':{path}')
            else:
                with open(os.path.join(ROOT, path), 'rb') as handle:
                    raw = handle.read(MAX_BYTES)
        except (OSError, subprocess.CalledProcessError):
            continue
        if b'\0' in raw[:8000]:
            continue
        findings += [(path, *hit) for hit in scan_text(raw[:MAX_BYTES].decode('utf-8', 'replace'))]
    return findings


def main(argv):
    findings = scan_repository(staged='--staged' in argv)
    for path, line, reason in findings:
        print(f'  - {path}{":" + str(line) if line else ""}: {reason}')
    if findings:
        print(f'FAILED: {len(findings)} possible secret(s) in tracked files. Remove them and rotate the credential.')
        return 1
    print('PASSED: no credentials or database copies in tracked files.')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
