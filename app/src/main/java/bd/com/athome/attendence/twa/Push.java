package bd.com.athome.attendence.twa;

import android.content.Context;

import androidx.core.app.NotificationManagerCompat;

import com.google.firebase.FirebaseApp;
import com.google.firebase.messaging.FirebaseMessaging;

/** The address of this phone at Firebase. Without google-services.json there is none, and everything else works as before. */
final class Push {
    private static volatile String token = "";

    private Push() {
    }

    static void fetch(Context context, Runnable done) {
        if (FirebaseApp.getApps(context).isEmpty()) {
            return;
        }
        FirebaseMessaging.getInstance().getToken().addOnSuccessListener(value -> {
            token = value;
            done.run();
        });
    }

    static void changed(String value) {
        token = value;
    }

    /** Empty as well when the person allows no notifications: then the server need not send any. */
    static String token(Context context) {
        return NotificationManagerCompat.from(context).areNotificationsEnabled() ? token : "";
    }
}
