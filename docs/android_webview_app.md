# Signtech Track — Native Android WebView App Guide

Ei app-ti age Bubblewrap TWA chhilo; ekhon eta full native Android WebView app (`bd.com.athome.attendence.twa`, `versionName 2.0.0`, `versionCode 5`). Chrome ba Digital Asset Links (`assetlinks.json`) er kono dependency charai direct sideload APK diye install ar use kora jabe.

---

## 1. APK Kothay Pabo?

1. GitHub repository-te **Actions** tab e jan.
2. **Build Android APK** workflow-ti open korun (`main` branch e `app/**` change hole auto-run hoy, othoba **Run workflow** diye manually chalano jay).
3. Workflow run shesh hole niche **Artifacts** section theke **`signtech-track-apk`** zip file-ti download korun.
4. Zip extract korle `app-release.apk` (ba debug fallback hole `app-debug.apk`) paben.

---

## 2. Phone e Install Kivabe Korbo? (Unknown Sources)

1. Downloaded `.apk` file-ti phone e copy/download korun.
2. File manager ba browser theke `.apk` file e tap korun.
3. Jodi **"Install unknown apps"** / **"Unknown sources"** permission chay, tahole **Settings** e giye oi browser/file manager er jonno **Allow from this source** on korun.
4. Back eshe **Install** button e tap korun.
5. Prothom bar app open korle Location, Camera, ar Notification permission chaile **Allow** korun.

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

Secrets set na thakle CI automatically debug-signed release APK build korbe, jeta testing/internal sideload er jonno kaj korbe.

---

## 4. App Update Flow

1. `applicationId` oboshshoi `bd.com.athome.attendence.twa` rakhte hobe ar production e **same keystore** diye sign korte hobe — tahole user er purono login session, cookies, ar offline queue na hariyei app update hobe.
2. Notun version release korar age `app/build.gradle` e:
   - `versionCode` baran (e.g. `5` → `6`)
   - `versionName` update korun (e.g. `"2.0.0"` → `"2.1.0"`)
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
