# Signtech Track — Native Android WebView App Guide

Ei app-ti age Bubblewrap TWA chhilo; ekhon eta full native Android WebView app (`bd.com.athome.attendence.twa`, `versionName 2.2.0`, `versionCode 7`). Chrome ba Digital Asset Links (`assetlinks.json`) er kono dependency charai direct sideload APK diye install ar use kora jabe.

---

## 1. APK Kothay Pabo?

1. GitHub repository-te **Actions** tab e jan.
2. **Build Android APK** workflow-ti open korun (`main` branch e `app/**` change hole auto-run hoy, othoba **Run workflow** diye manually chalano jay).
3. Workflow run shesh hole niche **Artifacts** section theke **`signtech-track-apk`** zip file-ti download korun.
4. Zip extract korle paben:
   - `app-release.apk` — keystore secret set thakle. Staff der eta-i din.
   - `app-debug.apk` — shudhu test er jonno. Secret na thakle release-ti `app-release-unsigned.apk` hoy, jeta phone e install hoy na.

---

## 2. Phone e Install Kivabe Korbo? (Unknown Sources)

1. Downloaded `.apk` file-ti phone e copy/download korun.
2. File manager ba browser theke `.apk` file e tap korun.
3. Jodi **"Install unknown apps"** / **"Unknown sources"** permission chay, tahole **Settings** e giye oi browser/file manager er jonno **Allow from this source** on korun.
4. Back eshe **Install** button e tap korun.
5. App ekta ekta kore permission chaibe: login er por Notification (keno lagbe seta age bole), check-in page e Location, photo tolar shomoy Camera. **Allow** korun.
6. Keu duibar "Don't allow" korle Android ar jiggesh kore na. Tokhon app nijei **Open settings** button dekhay.

---

## 3. Release Signing Secrets Kivabe Set Korbo?

GitHub e signed release APK pete hole ekbar keystore generate kore repo secrets e add korte hobe:

1. Local machine e keystore banan (jodi age theke na thake):
   ```bash
   keytool -genkey -v -keystore android.keystore -alias android -keyalg RSA -keysize 2048 -validity 10000
   ```
   > **Warning:** `android.keystore` kokhono Git repo te commit korben na (`.gitignore` e already block kora ache).

2. Keystore ke base64 e convert korun:
   ```bash
   base64 -w 0 android.keystore
   ```

3. GitHub Repo → **Settings** → **Secrets and variables** → **Actions** → **New repository secret** e giye ei 4-ta secret add korun:
   - `KEYSTORE_BASE64`: uporer base64 output
   - `KEYSTORE_PASSWORD`: keystore er password
   - `KEY_ALIAS`: e.g. `android`
   - `KEY_PASSWORD`: key er password

Local build eo key shudhu environment variable theke ashe (`KEYSTORE_PATH`, `KEYSTORE_PASSWORD`, `KEY_ALIAS`, `KEY_PASSWORD`). `local.properties` ba `gradle.properties` theke pore na. Variable na thakle release APK unsigned hoy.

---

## 4. App Update Flow

> **2.2.0 er jonno:** update er por staff der ekbar notun kore login korte hobe. Purono session phone er shathe bandha chhilo na, tai seta 30 din er app session hoy na.

1. `applicationId` oboshshoi `bd.com.athome.attendence.twa` rakhte hobe ar production e **same keystore** diye sign korte hobe — tahole user er purono login session, cookies, ar offline queue na hariyei app update hobe.
2. Notun version release korar age `app/build.gradle` e:
   - `versionCode` baran (e.g. `7` → `8`)
   - `versionName` update korun (e.g. `"2.2.0"` → `"2.3.0"`)
3. `main` branch e push korle **Build Android APK** workflow notun APK build kore artifact e diye dibe.
4. Phone e notun APK install korle **"Do you want to update this app?"** dekhabe — Update korlei kaj shesh.

---

## 5. Local build

Local Linux machine e debug APK build korte:

1. **JDK 17**: System e Java na thakle `openjdk-17-jdk` install korun, othoba user folder (`~/jdk17`) e Eclipse Temurin JDK 17 tar.gz extract korun:
   ```bash
   wget -O /tmp/jdk17.tar.gz "https://api.adoptium.net/v3/binary/latest/17/ga/linux/x64/jdk/hotspot/normal/eclipse"
   mkdir -p ~/jdk17 && tar -xzf /tmp/jdk17.tar.gz -C ~/jdk17 --strip-components=1
   export JAVA_HOME="$HOME/jdk17"
   export PATH="$JAVA_HOME/bin:$PATH"
   ```

2. **Android SDK**: `~/Android/Sdk` e Android SDK (`platforms;android-35`, `build-tools;35.0.0`, `platform-tools`) thakte hobe. Repo root e `local.properties` create korun (eta `.gitignore` e ache, commit korben na):
   ```properties
   sdk.dir=/home/pixie/Android/Sdk
   ```
   Ar environment variable set korun:
   ```bash
   export ANDROID_HOME="$HOME/Android/Sdk"
   ```

3. **Build, Lint & Unit Tests**:
   ```bash
   ./gradlew assembleDebug --stacktrace
   ./gradlew lint testDebugUnitTest
   ```
   Note: `app/build.gradle` e `platform('org.jetbrains.kotlin:kotlin-bom:1.8.22')` add kora hoyeche jate `kotlin-stdlib` ar `kotlin-stdlib-jdk7`/`jdk8` er duplicate class error na hoy.

4. **APK Output**:
   - Build output: `app/build/outputs/apk/debug/app-debug.apk`
   - Copy to Desktop:
     ```bash
     cp app/build/outputs/apk/debug/app-debug.apk ~/Desktop/signtech-track-debug.apk
     ```

---

## 6. App session ar web session

| | App | Web |
|---|---|---|
| Koto din | Login theke 30 din | Settings er idle time (default 30 minute) |
| Ekjon er koyta | 1 | 1 |
| Kise shesh hoy | Logout, admin force logout, password change, user disable, 30 din | Eki, ar idle time |

- App prothom bar chalu hole nijer ekta gopon random token banay ar HttpOnly cookie (`ft_app_device`) hishebe pathay. Login korle server token er hash `AppDevice` table e rakhe.
- App session shudhu oi token er shathe cholbe. Session cookie onno browser e copy korle kaj korbe na. User agent ekla kichu deyna.
- Notun phone e app login korle purono phone er app session shesh hoy. Web login app er session shesh kore na.
- Password change korle shob jaygay logout hoy, je phone/browser theke change kora hoyeche seta shoho.

Code: `apps/accounts/sessions.py`, `apps/accounts/middleware.py`.

---

## 7. Phone notification (Firebase) chalu kora

Eta chhara app build hoy ar chole, kintu app bondho thakle notification ashe na.

1. [Firebase console](https://console.firebase.google.com/) e project banan, Android app add korun: package `bd.com.athome.attendence.twa`.
2. `google-services.json` namiye:
   - CI er jonno: puro file er text `GOOGLE_SERVICES_JSON` name e GitHub Actions secret e din.
   - Local build er jonno: `app/google-services.json` e rakhun (Git ignore kora ache).
3. Project settings → **Service accounts** → **Generate new private key**. Oi JSON (ba tar base64) server er `FCM_SERVICE_ACCOUNT` environment variable e din. **Repo te rakhben na.**
4. Web ar worker (`python manage.py run_worker`) duitai restart korun. Pathanor kaj worker kore, outbox theke.
5. APK abar build kore install korun, login korun, notification **Turn on** korun.
6. Test: app bondho korun, admin theke ekta announcement din.

Tin-ta channel ache: Announcements, Tasks, Attendance. Phone er settings theke alada alada bondho kora jay. App khola thakle phone notification dekhay na, page er toast dekhay.

---

## 8. Emulator e test

`Build Android APK` workflow Android 10, 13 ar 15 emulator e `app/src/androidTest` chalay: login, photo ar GPS diye check-in, keyboard, download, print, back button, server problem page, notification tap. Test er server `app/src/androidTest/server/serve.sh` nijer khali database diye chole.

Nijer phone ba emulator e:

```bash
PYTHON=.venv/bin/python app/src/androidTest/server/serve.sh
adb reverse tcp:8000 tcp:8000
DEBUG_BASE_URL=http://localhost:8000 ./gradlew connectedDebugAndroidTest
```

Test version er nam `bd.com.athome.attendence.twa.localtest`, tai phone er asol app er pashe boshe, seta muche na. Test cholar shomoy phone dhorben na. Protibar `serve.sh` notun kore chalaben: ager bar er check-in theke gele test ta check-out hoye jay. GPS er jonno emulator e `adb emu geo fix 90.4125 23.8103` lagbe. **Asol Firebase message ei test e nei**, karon project er file repo te nei; upor er 6 number dhap hat e korte hobe.
