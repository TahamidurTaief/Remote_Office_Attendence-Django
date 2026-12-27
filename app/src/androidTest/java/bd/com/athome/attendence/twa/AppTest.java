package bd.com.athome.attendence.twa;

import static androidx.test.espresso.intent.Intents.intended;
import static androidx.test.espresso.intent.Intents.intending;
import static androidx.test.espresso.intent.Intents.times;
import static androidx.test.espresso.intent.matcher.IntentMatchers.hasAction;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import android.app.Activity;
import android.app.DownloadManager;
import android.app.Instrumentation;
import android.content.Context;
import android.content.Intent;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.SystemClock;
import android.provider.MediaStore;
import android.view.View;
import android.webkit.WebView;

import androidx.core.app.NotificationManagerCompat;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.test.core.app.ActivityScenario;
import androidx.test.espresso.intent.Intents;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import androidx.test.uiautomator.By;
import androidx.test.uiautomator.BySelector;
import androidx.test.uiautomator.StaleObjectException;
import androidx.test.uiautomator.UiDevice;
import androidx.test.uiautomator.UiObject2;
import androidx.test.uiautomator.Until;

import org.json.JSONArray;
import org.junit.Before;
import org.junit.FixMethodOrder;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TestWatcher;
import org.junit.runner.Description;
import org.junit.runner.RunWith;
import org.junit.runners.MethodSorters;

import java.io.InputStream;
import java.io.OutputStream;
import java.util.Random;
import java.util.Scanner;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import java.util.regex.Pattern;

/**
 * The app against the application on localhost (app/src/androidTest/server/serve.sh). The tests are one story and run in the order of
 * their names on a phone where the app was just installed: signing in comes first, and permissions are refused before they are given.
 */
@RunWith(AndroidJUnit4.class)
@FixMethodOrder(MethodSorters.NAME_ASCENDING)
public class AppTest {
    private static final long WAIT = 30_000;
    private static final BySelector ALLOW = By.res(Pattern.compile(".*:id/permission_allow(_foreground_only)?_button"));
    private static final BySelector DENY = By.res(Pattern.compile(".*:id/permission_deny(_and_dont_ask_again)?_button"));

    private final Instrumentation instrumentation = InstrumentationRegistry.getInstrumentation();
    private final Context context = instrumentation.getTargetContext();
    private final UiDevice phone = UiDevice.getInstance(instrumentation);
    private final BySelector openSettings = By.text(Pattern.compile("(?i)open settings")).pkg(context.getPackageName());
    private ActivityScenario<MainActivity> scenario;
    private MainActivity activity;

    @Rule
    public final TestWatcher pictures = new TestWatcher() {
        @Override
        protected void failed(Throwable problem, Description test) {
            try {
                phone.executeShellCommand("screencap -p /data/local/tmp/failed-" + test.getMethodName() + ".png");
            } catch (Exception e) {
                // the failure itself matters more
            }
        }

        @Override
        protected void finished(Description test) { // here and not in @After, or the picture would show the phone without the app
            if (scenario != null) {
                scenario.close();
            }
            try {
                phone.executeShellCommand("cmd statusbar collapse"); // or it would cover the next test
            } catch (Exception e) {
                throw new AssertionError(e);
            }
        }
    };

    @Before
    public void wake() throws Exception {
        phone.wakeUp();
        phone.executeShellCommand("settings put secure show_ime_with_hard_keyboard 1");
        phone.executeShellCommand("wm dismiss-keyguard");
    }

    // ── The story ───────────────────────────────────────────────────────

    @Test
    public void a_signInWithTheKeyboardAndAllowNotifications() throws Exception {
        open(null);
        until("location.pathname === '/login/'");
        assertNoDoublePadding();

        tap("#email");
        waitFor("the keyboard", this::keyboardIsOpen);
        SystemClock.sleep(1000); // until it stands still
        assertEquals("the page ends where the keyboard begins", keyboardHeight(), padding()[3]);
        assertNoDoublePadding();
        until("(() => { const box = document.activeElement.getBoundingClientRect(); return box.top >= 0 && box.bottom <= innerHeight })()");
        phone.executeShellCommand("input text staff@example.test");
        until("document.querySelector('#email').value === 'staff@example.test'");
        run("document.querySelector('#password').focus()");
        phone.executeShellCommand("input text emulator-only-1");
        until("document.querySelector('#password').value === 'emulator-only-1'");
        phone.executeShellCommand("input keyevent KEYCODE_ENTER");
        until("location.pathname === '/staff/home/' && !!window.ftApp && document.readyState === 'complete'");
        assertEquals("an app session has no idle lock", "true", run("document.documentElement.outerHTML.includes('ftLockScreen(0')"));

        // Notifications and the location are both asked for now, in either order but one at a time. Notifications with our reason first.
        BySelector reason = By.text(context.getString(R.string.notifications_title));
        boolean news = Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU, location = true;
        long end = SystemClock.uptimeMillis() + WAIT;
        while (news || location) {
            assertTrue("still to be asked: " + (news ? "notifications " : "") + (location ? "location" : ""), SystemClock.uptimeMillis() < end);
            if (news && phone.hasObject(reason)) {
                assertFalse("two questions at once", phone.hasObject(DENY));
                click(By.text(Pattern.compile("(?i)" + context.getString(R.string.notifications_allow))));
                click(ALLOW);
                news = false;
            } else if (phone.hasObject(DENY)) {
                click(DENY);
                location = false;
            }
            SystemClock.sleep(250);
        }
        waitFor("notifications", () -> NotificationManagerCompat.from(context).areNotificationsEnabled());
    }

    @Test
    public void b_refusedForGoodOffersTheSettings() throws Exception {
        open("/staff/check-in/");
        click(DENY); // the location for the second time, see a_
        click(openSettings);
        assertTrue(phone.wait(Until.hasObject(By.pkg("com.android.settings").depth(0)), WAIT));
        allow("ACCESS_COARSE_LOCATION");
        allow("ACCESS_FINE_LOCATION");
        phone.pressBack();

        open("/staff/check-in/");
        until("document.querySelector('#step-gps-text').textContent.includes('Ready')");
        tap("#step-photo-card");
        click(DENY);
        assertFalse("the first refusal is not final", phone.wait(Until.hasObject(openSettings), 1500));
        tap("#step-photo-card");
        click(DENY);
        assertNotNull(phone.wait(Until.findObject(openSettings), WAIT));
    }

    @Test
    public void c_checkInWithPhotoAndLocation() throws Exception {
        allowEverything();
        Intents.init();
        try {
            intending(hasAction(MediaStore.ACTION_IMAGE_CAPTURE)).respondWithFunction(this::takePhoto);
            open("/staff/check-in/");
            until("document.querySelector('#step-gps-text').textContent.includes('Ready')");
            tap("#step-photo-card");
            until("!document.querySelector('#submit-action-btn').disabled");
            intended(hasAction(MediaStore.ACTION_IMAGE_CAPTURE));
            for (String gallery : new String[]{Intent.ACTION_CHOOSER, Intent.ACTION_GET_CONTENT, Intent.ACTION_OPEN_DOCUMENT, Intent.ACTION_PICK}) {
                intended(hasAction(gallery), times(0));
            }
            run("document.querySelector('#submit-action-btn').scrollIntoView({block: 'center'})");
            tap("#submit-action-btn");
            until("location.pathname === '/staff/home/'");
            go("/staff/check-in/");
            until("document.querySelector('#submit-action-btn')?.textContent.includes('Check Out')");
        } finally {
            Intents.release();
        }
    }

    @Test
    public void d_files() throws Exception {
        allowEverything();
        open("/staff/home/");
        String name = "from-page-" + System.currentTimeMillis() + ".csv";
        run("(() => { const link = document.createElement('a'); link.href = URL.createObjectURL(new Blob(['Name,Days\\nRahim,21\\n'], {type: 'text/csv'}));"
                + "link.download = '" + name + "'; document.body.append(link); link.click(); link.remove(); URL.revokeObjectURL(link.href) })()");
        assertNotNull("told that the file is there", phone.wait(Until.findObject(By.text(name)), WAIT));
        try (Cursor found = context.getContentResolver().query(MediaStore.Downloads.EXTERNAL_CONTENT_URI, new String[]{MediaStore.MediaColumns._ID},
                MediaStore.MediaColumns.DISPLAY_NAME + "=?", new String[]{name}, null)) {
            assertTrue("in Downloads", found != null && found.moveToFirst());
            Uri file = Uri.withAppendedPath(MediaStore.Downloads.EXTERNAL_CONTENT_URI, found.getString(0));
            try (InputStream in = context.getContentResolver().openInputStream(file)) {
                assertEquals("Name,Days\nRahim,21\n", new Scanner(in, "UTF-8").useDelimiter("\\A").next());
            }
        }
        click(By.text(Pattern.compile("(?i)" + context.getString(R.string.close))));

        run("location.href = '/app-test/table/'");
        DownloadManager downloads = (DownloadManager) context.getSystemService(Context.DOWNLOAD_SERVICE);
        waitFor("the file of the server", () -> {
            try (Cursor done = downloads.query(new DownloadManager.Query().setFilterByStatus(DownloadManager.STATUS_SUCCESSFUL))) {
                return done.moveToFirst();
            }
        });
    }

    @Test
    public void e_print() throws Exception {
        open("/staff/home/");
        run("window.print()");
        assertTrue(phone.wait(Until.hasObject(By.pkg("com.android.printspooler")), WAIT));
        phone.pressBack();
    }

    @Test
    public void f_serverProblemIsNotCalledOffline() throws Exception {
        open("/staff/home/");
        run("location.href = '/app-test/broken/'");
        until("document.querySelector('#title')?.textContent === 'Server problem, try again'");
        phone.pressBack();
        until("location.pathname === '/staff/home/'");
    }

    @Test
    public void g_backClosesThenReturnsThenLeaves() throws Exception {
        allowEverything();
        open("/staff/home/");
        tap("#ft-mobile-bottom-nav [data-tab=attendance]"); // with a finger, as the back button skips pages that nobody touched
        until("location.pathname === '/staff/attendance/'");
        SystemClock.sleep(1000);
        tap("button[aria-label=\"Notifications\"]");
        until("[...document.querySelectorAll('.fixed.inset-0')].some((part) => part.offsetWidth > 0 && getComputedStyle(part).visibility !== 'hidden')");
        SystemClock.sleep(600);
        phone.pressBack();
        SystemClock.sleep(1500);
        assertEquals("only the dialog closed", "true", run("location.pathname === '/staff/attendance/'"));
        phone.pressBack();
        until("location.pathname === '/staff/home/' && !!window.ftApp");
        SystemClock.sleep(1000);
        phone.pressBack();
        SystemClock.sleep(700);
        assertFalse("one press at Home does not close the app", activity.isFinishing());
        phone.pressBack();
        waitFor("the app to close", () -> activity.isFinishing() || activity.isDestroyed());

        open("/staff/check-in/"); // opened from a notification: nothing to go back to
        phone.pressBack();
        until("location.pathname === '/staff/home/'");
    }

    @Test
    public void h_notificationOpensItsPage() throws Exception {
        allowEverything();
        open("/staff/home/");
        run("AndroidApp.showNews('missing', 'Emulator news', 'Tap me', '/staff/attendance/')");
        phone.pressHome();
        phone.openNotification();
        click(By.text("Emulator news"));
        until("location.pathname === '/staff/attendance/'");
        scenario.close();

        // What Android does with a message of Firebase while the app is closed: it starts the app with the data of the message.
        scenario = ActivityScenario.launch(new Intent(context, MainActivity.class).putExtra(MainActivity.EXTRA_PUSH_URL, "/staff/attendance/"));
        scenario.onActivity(started -> activity = started);
        until("location.pathname === '/staff/attendance/'");
    }

    @Test
    public void i_feelsLikeAnApp() throws Exception {
        open("/staff/home/");
        assertEquals("\"none\"", run("getComputedStyle(document.querySelector('#ft-main-content')).userSelect"));
        AtomicReference<Boolean> zoom = new AtomicReference<>();
        instrumentation.runOnMainSync(() -> zoom.set(web().getSettings().supportZoom()));
        assertFalse(zoom.get());
        assertNoDoublePadding();
        // Pulling at the very top loads the page again.
        run("window.stillHere = true");
        int[] size = {phone.getDisplayWidth(), phone.getDisplayHeight()};
        phone.swipe(size[0] / 2, size[1] / 3, size[0] / 2, size[1] * 9 / 10, 60);
        until("window.stillHere === undefined && location.pathname === '/staff/home/'");
    }

    // ── Page ────────────────────────────────────────────────────────────

    private void open(String path) {
        if (scenario != null) {
            scenario.close();
        }
        Intent intent = new Intent(context, MainActivity.class);
        if (path != null) {
            intent.putExtra(MainActivity.EXTRA_URL, path);
        }
        scenario = ActivityScenario.launch(intent);
        scenario.onActivity(started -> activity = started);
        if (path != null) {
            until("location.pathname === '" + path + "' && document.readyState === 'complete' && !!window.ftApp");
        }
    }

    private void go(String path) {
        run("location.href = '" + path + "'");
        until("location.pathname === '" + path + "' && document.readyState === 'complete' && !!window.ftApp");
    }

    private WebView web() {
        return activity.findViewById(R.id.webView);
    }

    private String run(String script) {
        CountDownLatch done = new CountDownLatch(1);
        AtomicReference<String> answer = new AtomicReference<>();
        instrumentation.runOnMainSync(() -> web().evaluateJavascript(script, value -> {
            answer.set(value);
            done.countDown();
        }));
        try {
            done.await(10, TimeUnit.SECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        return answer.get();
    }

    private void until(String condition) {
        long end = SystemClock.uptimeMillis() + WAIT * 2;
        while (SystemClock.uptimeMillis() < end) {
            if ("true".equals(run("(() => { try { return " + condition + " } catch (error) { return false } })()"))) {
                return;
            }
            SystemClock.sleep(250);
        }
        fail("Never true: " + condition + " | at " + run("location.href") + " | " + run("document.body?.innerText.replace(/\\s+/g, ' ').slice(0, 300)")
                + " | WebView " + run("navigator.userAgent.match(/Chrome\\/\\d+/)?.[0]"));
    }

    /** With a finger: the camera only opens after a real touch. */
    private void tap(String selector) throws Exception {
        String find = "[...document.querySelectorAll('" + selector + "')].find((one) => one.offsetWidth > 0)";
        until("!!" + find);
        run(find + ".scrollIntoView({block: 'nearest'})");
        String place = "(() => { const part = " + find + "; if (!part) return null; const box = part.getBoundingClientRect(), x = box.left + box.width / 2, y = box.top + box.height / 2,"
                + "top = document.elementFromPoint(x, y); return top && (part.contains(top) || top.contains(part)) ? [x * devicePixelRatio, y * devicePixelRatio] : null })()";
        String box = null, before;
        long end = SystemClock.uptimeMillis() + WAIT;
        do { // pages scroll smoothly: a finger waits until the button stands still, and cannot press what is covered
            assertTrue("never still and free to press: " + selector, SystemClock.uptimeMillis() < end);
            before = box;
            SystemClock.sleep(200);
            box = run(place);
        } while (box == null || "null".equals(box) || !box.equals(before));
        JSONArray point = new JSONArray(box);
        int[] corner = new int[2];
        instrumentation.runOnMainSync(() -> web().getLocationOnScreen(corner));
        phone.click(corner[0] + (int) point.getDouble(0), corner[1] + (int) point.getDouble(1));
    }

    private Instrumentation.ActivityResult takePhoto(Intent request) {
        Uri target = request.getParcelableExtra(MediaStore.EXTRA_OUTPUT);
        Bitmap photo = Bitmap.createBitmap(800, 600, Bitmap.Config.ARGB_8888);
        Random random = new Random(1);
        for (int x = 0; x < 800; x += 4) {
            for (int y = 0; y < 600; y += 4) {
                photo.setPixel(x, y, Color.rgb(random.nextInt(256), random.nextInt(256), random.nextInt(256)));
            }
        }
        try (OutputStream out = context.getContentResolver().openOutputStream(target)) {
            photo.compress(Bitmap.CompressFormat.JPEG, 80, out);
        } catch (Exception e) {
            throw new AssertionError(e);
        }
        return new Instrumentation.ActivityResult(Activity.RESULT_OK, null);
    }

    // ── Phone ───────────────────────────────────────────────────────────

    private interface Condition {
        boolean holds();
    }

    private void waitFor(String what, Condition condition) {
        long end = SystemClock.uptimeMillis() + WAIT;
        while (!condition.holds()) {
            assertTrue("Waited in vain for " + what, SystemClock.uptimeMillis() < end);
            SystemClock.sleep(250);
        }
    }

    private void click(BySelector selector) {
        for (int attempt = 0; ; attempt++) {
            UiObject2 part = phone.wait(Until.findObject(selector), WAIT);
            assertNotNull("Not on the screen: " + selector, part);
            try {
                part.click();
                break;
            } catch (StaleObjectException moved) { // still sliding in
                assertTrue("never stands still: " + selector, attempt < 5);
                SystemClock.sleep(300);
            }
        }
        SystemClock.sleep(700);
    }

    private void allow(String permission) throws Exception {
        phone.executeShellCommand("pm grant " + context.getPackageName() + " android.permission." + permission);
    }

    private void allowEverything() throws Exception {
        allow("CAMERA");
        allow("ACCESS_COARSE_LOCATION");
        allow("ACCESS_FINE_LOCATION");
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            allow("POST_NOTIFICATIONS");
        }
    }

    private WindowInsetsCompat insets() {
        AtomicReference<WindowInsetsCompat> insets = new AtomicReference<>();
        instrumentation.runOnMainSync(() -> insets.set(ViewCompat.getRootWindowInsets(activity.getWindow().getDecorView())));
        return insets.get();
    }

    private boolean keyboardIsOpen() {
        return insets().isVisible(WindowInsetsCompat.Type.ime());
    }

    private int keyboardHeight() {
        return insets().getInsets(WindowInsetsCompat.Type.ime()).bottom;
    }

    private int[] padding() {
        int[] sides = new int[4];
        instrumentation.runOnMainSync(() -> {
            View root = activity.findViewById(R.id.root);
            sides[0] = root.getPaddingLeft();
            sides[1] = root.getPaddingTop();
            sides[2] = root.getPaddingRight();
            sides[3] = root.getPaddingBottom();
        });
        return sides;
    }

    /** The app keeps clear of the bars, and the page is told that nothing is covered. */
    private void assertNoDoublePadding() {
        assertEquals(insets().getInsets(WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout()).top, padding()[1]);
        assertTrue(padding()[1] > 0);
        assertEquals("[0,0]", run("(() => { const probe = document.createElement('div'); probe.style = 'position:fixed;padding-top:env(safe-area-inset-top,0px);"
                + "padding-bottom:env(safe-area-inset-bottom,0px)'; document.body.append(probe); const style = getComputedStyle(probe);"
                + "const sides = [parseFloat(style.paddingTop), parseFloat(style.paddingBottom)]; probe.remove(); return sides })()"));
    }
}
