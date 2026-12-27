#!/bin/sh
# Starts the application for the tests on an emulator or a phone, with an empty database of its own:
#
#   PYTHON=.venv/bin/python app/src/androidTest/server/serve.sh
#   adb reverse tcp:8000 tcp:8000
#   DEBUG_BASE_URL=http://localhost:8000 ./gradlew connectedDebugAndroidTest
set -e
cd "$(dirname "$0")/../../../.."
folder=$(mktemp -d)
export PYTHONPATH="$PWD/app/src/androidTest/server:$PWD" DJANGO_SETTINGS_MODULE=app_test_settings
export SQLITE_PATH="$folder/test.sqlite3" MEDIA_ROOT="$folder/media" DATABASE_URL= DEBUG=True ENABLE_DEBUG_TOOLBAR=False
export APP_TEST_PASSWORD="${APP_TEST_PASSWORD:-emulator-only-1}"
"${PYTHON:-python}" manage.py migrate --verbosity 0
"${PYTHON:-python}" app/src/androidTest/server/seed.py
exec "${PYTHON:-python}" manage.py runserver --noreload "${PORT:-8000}"
