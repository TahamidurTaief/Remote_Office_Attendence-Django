package bd.com.athome.attendence.twa;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Base64;
import android.webkit.CookieManager;

import java.security.SecureRandom;

/**
 * A random secret of this installation. The server registers it at sign-in and ties the 30-day session to it
 * (apps/accounts/sessions.py). It travels as a cookie that pages cannot read, and it is not part of any backup.
 */
final class DeviceSecret {
    private static final String COOKIE = "ft_app_device";

    private DeviceSecret() {
    }

    static void sendWithEveryRequest(Context context) {
        String cookie = COOKIE + "=" + read(context) + "; Path=/; Max-Age=34560000; HttpOnly; SameSite=Lax";
        CookieManager.getInstance().setCookie(AppUrls.BASE, AppUrls.BASE.startsWith("https:") ? cookie + "; Secure" : cookie);
    }

    private static synchronized String read(Context context) {
        SharedPreferences store = context.getSharedPreferences("device", Context.MODE_PRIVATE);
        String secret = store.getString("secret", null);
        if (secret == null) {
            byte[] bytes = new byte[32];
            new SecureRandom().nextBytes(bytes);
            secret = Base64.encodeToString(bytes, Base64.URL_SAFE | Base64.NO_WRAP | Base64.NO_PADDING);
            store.edit().putString("secret", secret).apply();
        }
        return secret;
    }
}
