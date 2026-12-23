# Exposed secrets: rotation and clean-up

**Status when written (23 December 2026): both GitHub repositories, `TahamidurTaief/…` and `taieflab/…`, answer without
a login, so they are public.** Everything listed here must be treated as already copied by strangers. Removing a file
from the newest commit, making the repository private or rewriting history does not undo that. Only rotation does.

Nothing in this document contains a secret value. History has **not** been rewritten; that is the owner's decision.

## 1. What was exposed

Source: `git log --all --diff-filter=A --name-only`, and a look at which columns of the committed databases hold values.

| Item in history | Added in | What it reveals |
|---|---|---|
| `.env` | `cabb86f`, changed in `3ea6aa7`, untracked in `d7ad30d` | `SECRET_KEY` and host names. `DATABASE_URL` was `sqlite:///db.sqlite3`: **no** database password was committed |
| `android.keystore` | `cabb86f`, untracked in `d7ad30d` | The Android signing key. Its password can be guessed offline |
| `db.sqlite3`, `-shm`, `-wal` | `cabb86f`, `105296b`, `b9d4a5e` | Full database, see below |
| `db_old.sqlite3` | `e05dc1d` | Full database, including one MFA secret and the wrapped backup key |
| `before_seed.sqlite3` | `cb60b5e` | Full database |
| `backups/pre_seed/db_pre_seed_20260903_133408.sqlite3` | `d9e69ce` | Full database |
| `backups/files/fieldtrack_backup_*` (23 `.sqlite3`, 24 `.json`) | 17 to 31 July 2026 | Full databases and attendance exports |
| `media/attendance/photos/2026/07` to `/12` (2,164 paths, 931 different images, about 865 MB) | 16 July to 20 December 2026 | Check-in photos of staff. Some may come from test runs |
| `media/projects/task_attachments/` (139 paths, 12 different files) | July 2026 | Project screenshots and documents |
| `media/employees/documents/` (576 paths, 5 different files), `media/uploads/` | July 2026 onwards | Placeholder files written by tests, no real documents |

The databases hold, for up to 49 accounts and 44 employees: names, phone numbers, e-mail addresses, password hashes,
about 1,700 session rows, MFA backup codes, salaries and payroll results, leave reasons, about 7,300 GPS positions, and
one AI provider key. The key is stored in plain text in every copy made before secrets were encrypted. In later copies it
is encrypted with a key derived from the `SECRET_KEY` that is also in this list, so that encryption gives no protection.

Git also keeps the objects of deleted branches for a while, and forks and clones keep them for good.

## 2. Rotate, in this order

Take a backup first (Settings, Data & Audit, Backup) and keep it off the server. Allow about an hour of downtime for
steps 2 to 4.

1. **Close the door.** Make both repositories private (GitHub, Settings, General, Danger Zone). Check the *Forks* page:
   forks of a public repository stay public.
2. **Database password.** It is not in history, so this is a precaution. Do it if the password was ever sent around in
   plain text, or equals any other password in the list above:
   ```sql
   CREATE ROLE erp_new LOGIN PASSWORD '<random, 32+ characters>';
   GRANT ALL ON DATABASE <db> TO erp_new;
   REASSIGN OWNED BY <old_role> TO erp_new;   -- inside the application database
   ALTER ROLE <old_role> NOLOGIN;
   ```
   Update `DATABASE_URL`. In any case make sure that port 5432 is not reachable from the internet.
3. **`SECRET_KEY`.** Bank account and mobile wallet numbers, API keys, the SMTP password, inbound API secrets and the backup key are
   encrypted with keys derived from it. Changing it alone makes them unreadable, so re-encrypt in the same step:
   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(64))"     # the new key
   # set SECRET_KEY to the new key, stop the web workers, then:
   OLD_SECRET_KEY='<previous key>' python manage.py rotate_secret_key --dry-run
   OLD_SECRET_KEY='<previous key>' python manage.py rotate_secret_key
   ```
   It changes everything or nothing, prints counts only, and can be run again. Do not store `OLD_SECRET_KEY` in the
   hosting panel. Backups encrypted earlier still open afterwards, because the backup key itself does not change.
4. **Sessions.** The new `SECRET_KEY` makes existing sessions invalid. Remove the rows too, then start the workers:
   ```bash
   python manage.py shell -c "from django.contrib.sessions.models import Session; print(Session.objects.all().delete()[0])"
   ```
5. **Passwords.** The hashes can be attacked offline. Everyone sets a new password, administrators and payroll users
   first. Seeders create `admin@fieldtrack.com` with a published password: delete that account in production.
6. **MFA.** Everyone who had MFA switches it off and on again (new secret) and generates new backup codes.
7. **AI / Google keys.** Create new keys at the provider, enter them in Settings, Integrations, then delete the old ones
   at the provider and look at their usage since July 2026.
8. **Google Drive service account.** No credential was found in the committed databases. If one was ever used with the
   exposed `SECRET_KEY`, create a new key for the service account and delete the old one.
9. **SMTP.** Not in the committed `.env`. Change it if the same password is used anywhere above.
10. **VAPID (web push).** Not found in history. If the pair is replaced, every device has to allow notifications again.
11. **Inbound lead API keys.** Not in history (the feature is newer). Replacing them is still cheap: Settings, CRM.
12. **Android signing key.**
    - With *Play App Signing*, the committed key is only the upload key. Create a new one and ask for an upload key
      reset in Play Console (Test and release, App integrity):
      ```bash
      keytool -genkeypair -v -keystore upload-2027.keystore -alias upload -keyalg RSA -keysize 4096 -validity 10000
      keytool -export -rfc -keystore upload-2027.keystore -alias upload -file upload_certificate.pem
      ```
    - Without it (APK handed out directly), Android refuses an update signed with another key. Publish through Play App
      Signing, or have staff uninstall the old app and install the new one. Until then anyone who opens the old keystore
      can sign an "update" that phones accept.
    - Update the GitHub secrets `KEYSTORE_BASE64`, `KEYSTORE_PASSWORD`, `KEY_ALIAS`, `KEY_PASSWORD`, and set
      `TWA_SHA256_FINGERPRINT` to the new upload and Play signing fingerprints. Remove the old one last.
13. **People.** Staff photos, salaries and locations were published. Decide with management, and a lawyer if needed,
    whether staff have to be told.

## 3. Remove the files from history (owner only, optional, later)

Do this after rotation. It changes every commit id, breaks open pull requests, and everybody has to clone again. Do it
for **both** repositories.

```bash
pip install git-filter-repo
git clone --mirror git@github.com:<owner>/Remote_Office_Attendence-Django.git cleanup.git
cp -r cleanup.git cleanup-backup.git        # keep until everything is verified, then delete it
cd cleanup.git

cat > ../exposed-paths.txt <<'EOF'
.env
android.keystore
backups/files/
backups/pre_seed/
media/
tmp/
glob:*.sqlite3
glob:*.sqlite3-shm
glob:*.sqlite3-wal
EOF

git filter-repo --invert-paths --paths-from-file ../exposed-paths.txt
git log --all --diff-filter=A --name-only --format= | sort -u | grep -Ei 'sqlite3|keystore|^\.env$|^media/'   # no output
git push --force --mirror origin
```

`refs/pull/*` cannot be overwritten, so the push reports errors for them. Ask GitHub Support to remove the pull request
references and cached views and to run garbage collection. Until they do, old commits open by id.

The older `scripts/purge_media_sqlite_history.sh` covers only `media/` and `*.sqlite3`. Use the list above instead.

### Everybody clones again

An old clone that pushes brings all removed files back. Before the force push, everybody pushes their work. Afterwards:

```bash
mv Remote_Office_Attendence-Django old-checkout
git clone git@github.com:<owner>/Remote_Office_Attendence-Django.git
# copy .env from old-checkout by hand, then delete old-checkout
```

Do not `git pull` into an old clone. Delete and recreate deployment checkouts, CI caches and forks as well.

## 4. Check afterwards

- [ ] Both repositories ask for a login in a private browser window.
- [ ] The database port is closed from outside; the old role, if replaced, cannot log in.
- [ ] `rotate_secret_key` reports `Re-encrypted 0 value(s)` on a second run.
- [ ] An employee's bank details show the right last four digits, and a payroll bank export has complete numbers.
- [ ] Settings: test e-mail, AI test and "send test lead" work. An encrypted backup from before the change downloads.
- [ ] A browser that was signed in before has to sign in again.
- [ ] The old AI key is refused by the provider.
- [ ] `/.well-known/assetlinks.json` shows the new fingerprints and the new app opens without an address bar.
- [ ] `python scripts/check_secrets.py` passes.

## 5. So that it does not happen again

`scripts/check_secrets.py` fails on tracked databases, keystores, `.env` files, backup output and values that look like
keys. It runs as part of `scripts/verify_ui.py`, in the pre-commit hook and in CI. Switch the hook on once per clone:

```bash
git config core.hooksPath .githooks
```
