package bd.com.athome.attendence.twa;

import android.webkit.JavascriptInterface;

/**
 * What a page may ask the app for, as window.AndroidApp. Called on a thread of the WebView, not on the main thread. Every method but
 * the retry of the built-in problem page answers only pages of our own server.
 */
public class AppBridge {
    private final MainActivity app;
    private final FileSaver files;

    AppBridge(MainActivity app, FileSaver files) {
        this.app = app;
        this.files = files;
    }

    private boolean ours() {
        return app.isOnOurPage();
    }

    @JavascriptInterface
    public String getAppVersion() {
        return BuildConfig.VERSION_NAME;
    }

    @JavascriptInterface
    public void retryLastUrl() {
        app.runOnUiThread(app::retry);
    }

    /** News that the page found itself, for phones that Firebase does not reach. */
    @JavascriptInterface
    public void showNews(String type, String title, String body, String url) {
        if (ours()) {
            app.showNotification(Channels.forType(type), title, body, url);
        }
    }

    /** The same for pages that were loaded before the channels existed. */
    @JavascriptInterface
    public void showNotification(String title, String body, String url) {
        showNews("", title, body, url);
    }

    @JavascriptInterface
    public void signedIn() {
        if (ours()) {
            app.runOnUiThread(app::askForNotifications);
        }
    }

    @JavascriptInterface
    public String pushToken() {
        return ours() ? Push.token(app) : "";
    }

    @JavascriptInterface
    public String permissionState(String name) {
        return ours() ? app.permissions.state("camera".equals(name) ? Permissions.CAMERA : Permissions.LOCATION) : "ask";
    }

    @JavascriptInterface
    public void openSettings() {
        if (ours()) {
            app.runOnUiThread(app.permissions::openSettings);
        }
    }

    @JavascriptInterface
    public void allowPull(boolean yes) {
        if (ours()) {
            app.refresh.allow(yes);
        }
    }

    @JavascriptInterface
    public void haptic() {
        if (ours()) {
            app.runOnUiThread(app::tick);
        }
    }

    @JavascriptInterface
    public void print(String title) {
        if (ours()) {
            app.runOnUiThread(() -> app.print(title));
        }
    }

    @JavascriptInterface
    public String saveStart(String name, String type) {
        return ours() ? files.start(name, type) : "";
    }

    @JavascriptInterface
    public boolean saveChunk(String id, String base64) {
        return ours() && files.write(id, base64);
    }

    @JavascriptInterface
    public boolean saveEnd(String id, boolean complete) {
        FileSaver.Saved file = files.end(id, complete && ours());
        if (file != null) {
            app.runOnUiThread(() -> app.offerToOpen(file));
        }
        return file != null;
    }
}
