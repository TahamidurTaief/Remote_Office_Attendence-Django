# FieldTrack Deployment Checklist

Follow this checklist when deploying the FieldTrack application to a staging or production environment.

## 1. Environment Variables Configuration

Create a `.env` file in the project root directory or supply these variables directly to your container/hosting environment:

```env
# Set to False in staging and production!
DEBUG=False

# Django Secret Key (Generate a secure, random string)
SECRET_KEY=production-secret-key-change-me
# Without SECRET_KEY, every process (web server, scheduled tasks) reads the key from this file.
# Keep it on a persistent volume and back it up: bank accounts and API keys are encrypted with it.
# SECRET_KEY_FILE=/app/data/secret_key

# Redirection settings
SECURE_SSL_REDIRECT=True

# Database connection URL (e.g. PostgreSQL or SQLite)
# Example: postgres://db_user:db_password@db_host:5432/fieldtrack_db
DATABASE_URL=sqlite:///db.sqlite3

# Permitted hostname lists
ALLOWED_HOSTS=trackme.signtechlimited.com,localhost

# CSRF Trusted Origins (required for form submissions in Django 4.x+)
CSRF_TRUSTED_ORIGINS=https://trackme.signtechlimited.com

# Android TWA SHA-256 fingerprints for Digital Asset Links verification
# Comma-separated list: Upload Key SHA-256 + Play App Signing Key SHA-256
# Example: 1A:2B:3C:...,4D:5E:6F:...
TWA_SHA256_FINGERPRINT=REPLACE_WITH_REAL_SHA256_FINGERPRINT
```

---

## 2. local Build & Asset Steps

### Tailwind CSS Compilation
FieldTrack uses JIT-compiled Tailwind CSS. You must build the minified production CSS bundle before deploying:
1. Ensure Node.js is installed.
2. Initialize Node dependencies if not already done:
   ```bash
   python manage.py tailwind install
   ```
3. Run the production build command:
   ```bash
   python manage.py tailwind build
   ```

---

## 3. Database & Static Files

### Run Database Migrations
Always run database migrations to keep the database schema in sync:
```bash
python manage.py migrate
```

### Collect Static Files
Gather all static files (CSS, JS, images, fonts) into the root static assets directory:
```bash
python manage.py collectstatic --no-input
```

---

## 4. Audio & UI Assets Notes

### Sound-Effects Engine
- **No Physical Asset Files**: The application uses a synthesized Web Audio API sound effects engine directly in the browser. There are no `.mp3` or `.wav` files to host or manage.
- **Mute Toggle Persistence**: The user's audio preferences are saved in the client's browser `localStorage` (key: `sound_muted`). A mute toggle switch is available in both the admin and staff navigation layouts.

---

## 5. Android TWA & Google Play Store Release

### 1. Extract Upload Key SHA-256 Fingerprint
Run `keytool` against your release keystore (keep `android.keystore` out of git — never commit it):
```bash
keytool -list -v -keystore android.keystore -alias android
```
Copy the **SHA256** value (uppercase, colon-separated).

### 2. Get Play App Signing SHA-256 Fingerprint
In **Google Play Console**:
1. Open your app → **Test and release** (or **Setup**) → **App integrity** → **App signing**.
2. Under **App signing key certificate**, copy the **SHA-256 certificate fingerprint**.

### 3. Configure `TWA_SHA256_FINGERPRINT`
Set `TWA_SHA256_FINGERPRINT` in your production environment as a comma-separated list containing **both** the upload key and Play App Signing key fingerprints:
```env
TWA_SHA256_FINGERPRINT=AA:BB:CC:...,11:22:33:...
```
`/.well-known/assetlinks.json` automatically splits on commas, uppercases/trims values, filters out placeholders, and logs a warning if no valid fingerprint is configured.

### 4. `twa-manifest.json` & Store Listing Assets
- Keep `twa-manifest.json` `fingerprints` populated with the same SHA-256 list locally if needed by Bubblewrap, and **never commit `android.keystore`**.
- Generate Play Store listing assets (`static/store/`):
  ```bash
  python scripts/make_store_assets.py
  ```
  This creates the 512×512 app icon, 1024×500 feature graphic (`#0F172A`), and 4× 1080×1920 phone screenshots.
