package bd.com.athome.attendence.twa;

import java.net.URI;
import java.net.URISyntaxException;

/** Which addresses belong to us. Only those get the bridge, the cookies, the camera and the location. */
final class AppUrls {
    static final String BASE = BuildConfig.BASE_URL;
    static final String HOME = BASE + "/staff/home/";
    static final String PROBLEM_PAGE = "file:///android_asset/offline.html";

    private AppUrls() {
    }

    static boolean isTrusted(String url) {
        return isTrusted(url, BASE);
    }

    static boolean isTrusted(String url, String base) {
        try {
            URI given = new URI(url), ours = new URI(base);
            return ours.getScheme().equalsIgnoreCase(given.getScheme()) && ours.getHost().equalsIgnoreCase(given.getHost())
                    && ours.getPort() == given.getPort() && given.getUserInfo() == null;
        } catch (URISyntaxException | NullPointerException e) {
            return false;
        }
    }

    /** Full address for a path of ours or a full address of ours, else null. For links from notifications and other apps. */
    static String resolve(String link) {
        if (link == null) {
            return null;
        }
        String text = link.trim();
        String url = text.startsWith("/") && !text.startsWith("//") && text.indexOf('\\') < 0 ? BASE + text : text;
        return isTrusted(url) ? url : null;
    }

    static boolean isLogin(String url) {
        return url != null && url.startsWith(BASE + "/login/");
    }

    static boolean isProblemPage(String url) {
        return url != null && url.startsWith(PROBLEM_PAGE);
    }
}
