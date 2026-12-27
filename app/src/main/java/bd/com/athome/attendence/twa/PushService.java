package bd.com.athome.attendence.twa;

import androidx.annotation.NonNull;

import com.google.firebase.messaging.FirebaseMessagingService;
import com.google.firebase.messaging.RemoteMessage;

/**
 * While the app is closed or in the background Android shows the messages itself; a tap starts MainActivity with "url".
 * They only arrive here while the app is open. Then the page shows a toast and the phone shows nothing, so nothing is told twice.
 */
public class PushService extends FirebaseMessagingService {
    @Override
    public void onMessageReceived(@NonNull RemoteMessage message) {
        MainActivity.tellPage("window.ftApp && ftApp.news()");
    }

    @Override
    public void onNewToken(@NonNull String token) {
        Push.changed(token);
        MainActivity.tellPage("window.ftApp && ftApp.register()");
    }
}
