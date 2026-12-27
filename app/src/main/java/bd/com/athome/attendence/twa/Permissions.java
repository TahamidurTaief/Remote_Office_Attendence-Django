package bd.com.athome.attendence.twa;

import android.Manifest;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;

import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.appcompat.app.AlertDialog;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Deque;
import java.util.IdentityHashMap;
import java.util.List;
import java.util.Map;

/** Asks for one permission at a time. Android drops a question that is put while another one is open. */
final class Permissions {
    interface Answer {
        void on(boolean granted);
    }

    static final String[] CAMERA = {Manifest.permission.CAMERA};
    static final String[] LOCATION = {Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION};

    private static final String[] NOTIFICATIONS = {"android.permission.POST_NOTIFICATIONS"};

    private static final int NEVER_REFUSED = 0, REFUSED = 1, REFUSED_FOR_GOOD = 2;

    private final AppCompatActivity activity;
    private final SharedPreferences store;
    private final ActivityResultLauncher<String[]> launcher;
    private final Deque<Runnable> waiting = new ArrayDeque<>();
    private boolean busy;
    private final Map<String[], List<Answer>> open = new IdentityHashMap<>();
    private String[] asked;
    private boolean toldAboutLocation;

    /** Create it in the constructor or in a field of the activity, as launchers have to be. */
    Permissions(AppCompatActivity activity, Context context) {
        this.activity = activity;
        store = context.getSharedPreferences("permissions", Context.MODE_PRIVATE);
        launcher = activity.registerForActivityResult(new ActivityResultContracts.RequestMultiplePermissions(), result -> answered());
    }

    void ask(String[] permissions, Answer whenAnswered) {
        ask(permissions, whenAnswered, false);
    }

    private void ask(String[] permissions, Answer whenAnswered, boolean nextInLine) {
        if (isGranted(permissions)) {
            whenAnswered.on(true);
            return;
        }
        List<Answer> same = open.get(permissions);
        if (same != null) { // two parts of a page ask for the same thing: one question, or the second refusal would be final
            same.add(whenAnswered);
            return;
        }
        open.put(permissions, new ArrayList<>(Collections.singletonList(whenAnswered)));
        Runnable question = () -> {
            if (isGranted(permissions)) { // allowed in the settings meanwhile
                tell(permissions, true);
                next();
                return;
            }
            asked = permissions;
            launcher.launch(permissions);
        };
        if (nextInLine) { // called from an open dialog, which goes on with the line when it closes
            waiting.addFirst(question);
        } else {
            enqueue(question);
        }
    }

    private void tell(String[] permissions, boolean granted) {
        List<Answer> answers = open.remove(permissions);
        if (answers != null) {
            for (Answer answer : answers) {
                answer.on(granted);
            }
        }
    }

    /** After signing in, once: first the reason, then the question of Android. */
    void askForNotifications(Runnable whenAllowed) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU || store.getBoolean("notifications_explained", false)) {
            return;
        }
        if (isGranted(NOTIFICATIONS)) {
            return;
        }
        enqueue(() -> {
            if (store.getBoolean("notifications_explained", false)) { // two pages opened before the first question was answered
                next();
                return;
            }
            store.edit().putBoolean("notifications_explained", true).apply(); // now, not while another question is still open
            show(new AlertDialog.Builder(activity)
                .setTitle(R.string.notifications_title)
                .setMessage(R.string.notifications_reason)
                .setPositiveButton(R.string.notifications_allow, (dialog, button) -> ask(NOTIFICATIONS, granted -> {
                    if (granted) {
                        whenAllowed.run();
                    }
                }, true)) // before whatever else waits: the person just agreed to this one
                .setNegativeButton(R.string.not_now, null));
        });
    }

    /** "granted", "ask", or "blocked" when Android does not ask any more. */
    String state(String[] permissions) {
        if (isGranted(permissions)) {
            return "granted";
        }
        return store.getInt(permissions[0], NEVER_REFUSED) == REFUSED_FOR_GOOD && !mayAskAgain(permissions) ? "blocked" : "ask";
    }

    void openSettings() {
        activity.startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", activity.getPackageName(), null)));
    }

    /**
     * What to remember after a refusal. Android tells nobody that it stopped asking: it only no longer wants a reason to be shown,
     * which is also so before the first question and after a question that was swiped away. The second time it is final.
     */
    static int afterRefusal(int before, boolean mayAskAgain) {
        return !mayAskAgain && before != NEVER_REFUSED ? REFUSED_FOR_GOOD : REFUSED;
    }

    private void answered() {
        String[] permissions = asked;
        asked = null;
        if (permissions == null) { // the activity was created anew while the question was open
            next();
            return;
        }
        boolean granted = isGranted(permissions);
        int before = store.getInt(permissions[0], NEVER_REFUSED);
        store.edit().putInt(permissions[0], granted ? NEVER_REFUSED : afterRefusal(before, mayAskAgain(permissions))).apply();
        tell(permissions, granted);
        boolean location = permissions == LOCATION;
        if ((permissions == CAMERA || location && !toldAboutLocation) && "blocked".equals(state(permissions))) {
            // Pages ask for the location again and again, so that is said once; the page keeps a button for it.
            toldAboutLocation |= location;
            show(new AlertDialog.Builder(activity)
                    .setTitle(location ? R.string.location_blocked_title : R.string.camera_blocked_title)
                    .setMessage(location ? R.string.location_blocked_text : R.string.camera_blocked_text)
                    .setPositiveButton(R.string.open_settings, (dialog, button) -> openSettings())
                    .setNegativeButton(R.string.not_now, null));
        } else {
            next();
        }
    }

    private void enqueue(Runnable question) {
        waiting.add(question);
        if (!busy) {
            next();
        }
    }

    private void next() {
        Runnable question = activity.isFinishing() ? null : waiting.poll();
        busy = question != null;
        if (busy) {
            question.run();
        }
    }

    private void show(AlertDialog.Builder dialog) {
        dialog.setOnDismissListener(closed -> next()).show();
    }

    private boolean isGranted(String[] permissions) { // an approximate location is enough to answer the page
        for (String permission : permissions) {
            if (ContextCompat.checkSelfPermission(activity, permission) == PackageManager.PERMISSION_GRANTED) {
                return true;
            }
        }
        return false;
    }

    private boolean mayAskAgain(String[] permissions) {
        return ActivityCompat.shouldShowRequestPermissionRationale(activity, permissions[0]);
    }
}
