package bd.com.athome.attendence.twa;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.app.PendingIntent;
import android.content.ActivityNotFoundException;
import android.content.Context;
import android.content.Intent;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.print.PrintAttributes;
import android.print.PrintManager;
import android.provider.MediaStore;
import android.view.HapticFeedbackConstants;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.GeolocationPermissions;
import android.webkit.PermissionRequest;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebBackForwardList;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import androidx.activity.OnBackPressedCallback;
import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.appcompat.app.AlertDialog;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.NotificationCompat;
import androidx.core.app.NotificationManagerCompat;
import androidx.core.content.FileProvider;
import androidx.core.graphics.Insets;
import androidx.core.splashscreen.SplashScreen;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import androidx.webkit.WebSettingsCompat;
import androidx.webkit.WebViewFeature;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.lang.ref.WeakReference;

/** One window with the web application in it, and everything a browser would do around it. */
public class MainActivity extends AppCompatActivity {

    /** Full address, from our own notifications and shortcuts. */
    public static final String EXTRA_URL = "extra_url";
    /** Path, from Firebase: the "url" of app_push.build_message. */
    public static final String EXTRA_PUSH_URL = "url";
    private static final String STATE_LAST_FAILED_URL = "state_last_failed_url";
    private static final long BACK_PRESS_INTERVAL_MS = 2000L;
    private static final long SPLASH_TIMEOUT_MS = 6000L;

    private static WeakReference<MainActivity> visible = new WeakReference<>(null);

    final Handler mainHandler = new Handler(Looper.getMainLooper());
    Permissions permissions;
    AppRefreshLayout refresh;
    private WebView webView;

    private volatile boolean onOurPage;
    private volatile boolean firstPageLoaded;
    private boolean offline; // the page about the missing connection is shown, not the one about the server
    private String lastFailedUrl = AppUrls.HOME;

    private long lastBackPress;
    private boolean askingPage;
    private String forgetUpTo; // the page that Back left for Home

    private String lastRedirectUrl = "";
    private int redirectCount;
    private long redirectWindowStart;

    private ValueCallback<Uri[]> fileCallback;
    private Uri cameraUri;
    private boolean cameraOnly;

    private ConnectivityManager connectivityManager;
    private ConnectivityManager.NetworkCallback networkCallback;

    private final ActivityResultLauncher<Intent> fileLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                Uri[] files = null;
                if (result.getResultCode() == Activity.RESULT_OK) {
                    Intent data = result.getData();
                    if (!cameraOnly && data != null && (data.getData() != null || data.getClipData() != null)) {
                        files = WebChromeClient.FileChooserParams.parseResult(result.getResultCode(), data);
                    } else if (cameraUri != null) {
                        files = new Uri[]{cameraUri};
                    }
                }
                answerFiles(files);
            });

    @Override
    protected void onCreate(@Nullable Bundle savedInstanceState) {
        SplashScreen splashScreen = SplashScreen.installSplashScreen(this);
        super.onCreate(savedInstanceState);
        permissions = new Permissions(this, this);

        splashScreen.setKeepOnScreenCondition(() -> !firstPageLoaded);
        mainHandler.postDelayed(() -> firstPageLoaded = true, SPLASH_TIMEOUT_MS);

        setContentView(R.layout.activity_main);
        refresh = findViewById(R.id.swipeRefresh);
        webView = findViewById(R.id.webView);
        configureWindow(findViewById(R.id.root));
        Channels.create(this);
        if (BuildConfig.DEBUG) {
            WebView.setWebContentsDebuggingEnabled(true);
        }

        refresh.setWebView(webView);
        refresh.setColorSchemeColors(Color.parseColor("#1877F2"));
        refresh.setOnRefreshListener(() -> {
            if (AppUrls.isProblemPage(webView.getUrl())) {
                retry();
            } else {
                webView.reload();
            }
        });
        configureWebView();
        configureBackNavigation();
        registerNetworkCallback();
        DeviceSecret.sendWithEveryRequest(this);
        Push.fetch(this, () -> run("window.ftApp && ftApp.register()"));

        if (savedInstanceState != null) {
            lastFailedUrl = savedInstanceState.getString(STATE_LAST_FAILED_URL, AppUrls.HOME);
            if (webView.restoreState(savedInstanceState) != null && webView.getUrl() != null) {
                return;
            }
        }
        String url = urlFrom(getIntent());
        webView.loadUrl(url != null ? url : AppUrls.HOME);
    }

    @Override
    protected void onNewIntent(@NonNull Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        String url = urlFrom(intent);
        if (url != null) {
            webView.loadUrl(url);
        }
    }

    @Nullable
    private static String urlFrom(@Nullable Intent intent) {
        if (intent == null) {
            return null;
        }
        String url = AppUrls.resolve(intent.getStringExtra(EXTRA_URL));
        if (url == null) {
            url = AppUrls.resolve(intent.getStringExtra(EXTRA_PUSH_URL));
        }
        return url != null ? url : AppUrls.resolve(intent.getDataString());
    }

    // ── Window ──────────────────────────────────────────────────────────

    /**
     * The window reaches behind the system bars, always so from Android 15 on. A WebView before version 136 does not tell the page
     * how much of it is covered, a newer one does. So the space is kept free here for all of them, and the page is told that nothing
     * is covered: consumed insets would not be passed on, and a newer WebView would keep what it heard last.
     */
    private void configureWindow(View root) {
        WindowCompat.setDecorFitsSystemWindows(getWindow(), false);
        boolean dark = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        int color = Color.parseColor(dark ? "#0F172A" : "#1877F2");
        root.setBackgroundColor(color); // what is seen behind the bars
        getWindow().setStatusBarColor(color);
        getWindow().setNavigationBarColor(color);
        WindowInsetsControllerCompat bars = WindowCompat.getInsetsController(getWindow(), root);
        bars.setAppearanceLightStatusBars(false);
        bars.setAppearanceLightNavigationBars(false);

        int covered = WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout();
        int keyboard = WindowInsetsCompat.Type.ime();
        ViewCompat.setOnApplyWindowInsetsListener(root, (view, insets) -> {
            Insets edges = insets.getInsets(covered | keyboard); // the larger one of each side
            view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
            return new WindowInsetsCompat.Builder(insets)
                    .setInsets(WindowInsetsCompat.Type.systemBars(), Insets.NONE)
                    .setInsets(WindowInsetsCompat.Type.displayCutout(), Insets.NONE)
                    .setInsets(keyboard, Insets.NONE)
                    .setDisplayCutout(null)
                    .build();
        });
    }

    // ── Pages ───────────────────────────────────────────────────────────

    @SuppressLint("SetJavaScriptEnabled")
    private void configureWebView() {
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setGeolocationEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(true);
        settings.setAllowFileAccessFromFileURLs(false);
        settings.setAllowUniversalAccessFromFileURLs(false);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setDisplayZoomControls(false);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            settings.setSafeBrowsingEnabled(true);
        }
        settings.setUserAgentString(settings.getUserAgentString() + " SigntechApp/" + BuildConfig.VERSION_NAME);

        if (WebViewFeature.isFeatureSupported(WebViewFeature.ALGORITHMIC_DARKENING)) {
            WebSettingsCompat.setAlgorithmicDarkeningAllowed(settings, false);
        } else if (WebViewFeature.isFeatureSupported(WebViewFeature.FORCE_DARK)) {
            WebSettingsCompat.setForceDark(settings, WebSettingsCompat.FORCE_DARK_OFF);
        }

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, false);
        webView.addJavascriptInterface(new AppBridge(this, new FileSaver(getApplicationContext())), "AndroidApp");
        webView.setWebViewClient(new PageClient());
        webView.setWebChromeClient(new ChromeClient());
        webView.setDownloadListener((url, agent, disposition, type, length) -> download(url, agent, disposition, type));
    }

    private final class PageClient extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            String url = request.getUrl().toString();
            if (!AppUrls.isTrusted(url)) {
                openOutside(request.getUrl());
                return true;
            }
            if (isRedirectLoop(url)) {
                Toast.makeText(MainActivity.this, "Redirect loop detected", Toast.LENGTH_SHORT).show();
                return true;
            }
            return false;
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            onOurPage = AppUrls.isTrusted(url);
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            firstPageLoaded = true;
            refresh.setRefreshing(false);
            forgetHistory(view, url);
            CookieManager.getInstance().flush();
        }

        @Override
        public void onPageCommitVisible(WebView view, String url) { // earlier than finished, but only from Android 6
            forgetHistory(view, url);
        }

        /** Android can report the page that is being left once more; clearing then would keep it, and Home would lead back to it. */
        private void forgetHistory(WebView view, String url) {
            if (forgetUpTo != null && !forgetUpTo.equals(url)) {
                forgetUpTo = null;
                view.clearHistory();
            }
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (request.isForMainFrame()) {
                showProblem(request.getUrl().toString(), true);
            }
        }

        @Override
        public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse response) {
            if (request.isForMainFrame() && response.getStatusCode() >= 500) {
                showProblem(request.getUrl().toString(), false);
            }
        }
    }

    private void showProblem(String failedUrl, boolean noConnection) {
        if (AppUrls.isTrusted(failedUrl)) {
            lastFailedUrl = failedUrl;
        }
        offline = noConnection;
        webView.loadUrl(AppUrls.PROBLEM_PAGE + (noConnection ? "?kind=offline" : "?kind=server"));
    }

    void retry() {
        webView.loadUrl(lastFailedUrl);
    }

    boolean isOnOurPage() {
        return onOurPage;
    }

    /** Runs a script in the page, if it is one of ours. On the main thread. */
    private void run(String script) {
        if (onOurPage && !isDestroyed()) {
            webView.evaluateJavascript(script, null);
        }
    }

    /** For PushService: only an open app has a page to talk to. */
    static void tellPage(String script) {
        MainActivity app = visible.get();
        if (app != null) {
            app.mainHandler.post(() -> app.run(script));
        }
    }

    private boolean isRedirectLoop(String url) {
        long now = System.currentTimeMillis();
        if (url.equals(lastRedirectUrl) && now - redirectWindowStart < 2000L) {
            return ++redirectCount > 10;
        }
        lastRedirectUrl = url;
        redirectWindowStart = now;
        redirectCount = 1;
        return false;
    }

    private void openOutside(Uri uri) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri));
        } catch (ActivityNotFoundException e) {
            Toast.makeText(this, "No app found to open link", Toast.LENGTH_SHORT).show();
        }
    }

    // ── Back ────────────────────────────────────────────────────────────

    private void configureBackNavigation() {
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                if (!onOurPage || askingPage) { // the built-in page, or a page that does not answer
                    askingPage = false;
                    goBack(null);
                    return;
                }
                askingPage = true;
                webView.evaluateJavascript("window.ftApp ? ftApp.back() : null", answer -> {
                    if (askingPage && !isDestroyed()) {
                        askingPage = false;
                        goBack(answer);
                    }
                });
            }
        });
    }

    /** A dialog first, then the page before, then Home, then out. */
    private void goBack(@Nullable String answer) {
        boolean closed = false, atHome = false;
        String home = AppUrls.HOME, url = webView.getUrl();
        try { // a JSON text inside a JSON text
            JSONObject page = new JSONObject(new JSONArray("[" + answer + "]").getString(0));
            closed = page.optBoolean("closed");
            atHome = page.optBoolean("atHome");
            String path = AppUrls.resolve(page.optString("home"));
            home = path != null ? path : home;
        } catch (JSONException e) {
            // not a page of the application
        }
        if (closed) {
            return;
        }
        if (!AppUrls.isLogin(url)) {
            int steps = stepsBack();
            if (steps < 0) {
                webView.goBackOrForward(steps);
                return;
            }
            boolean homeFailed = AppUrls.isProblemPage(url) && home.equals(lastFailedUrl);
            if (!atHome && !homeFailed && !home.equals(url)) {
                forgetUpTo = url;
                webView.loadUrl(home);
                return;
            }
        }
        long now = System.currentTimeMillis();
        if (now - lastBackPress < BACK_PRESS_INTERVAL_MS) {
            finish();
        } else {
            lastBackPress = now;
            Toast.makeText(this, R.string.back_again, Toast.LENGTH_SHORT).show();
        }
    }

    /** How far back the last real page is. The sign-in page and the page about a problem are left out; 0 when there is none. */
    private int stepsBack() {
        WebBackForwardList pages = webView.copyBackForwardList();
        int now = pages.getCurrentIndex();
        String current = AppUrls.isProblemPage(webView.getUrl()) ? lastFailedUrl : webView.getUrl();
        for (int index = now - 1; index >= 0; index--) {
            String url = pages.getItemAtIndex(index).getUrl();
            if (AppUrls.isTrusted(url) && !AppUrls.isLogin(url) && !url.equals(current)) {
                return index - now;
            }
        }
        return 0;
    }

    // ── Camera, location, files ─────────────────────────────────────────

    private final class ChromeClient extends WebChromeClient {
        /** Instead of the grey play sign that stands over a camera picture before it starts. */
        @Override
        public Bitmap getDefaultVideoPoster() {
            return Bitmap.createBitmap(1, 1, Bitmap.Config.ARGB_8888);
        }

        @Override
        public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback callback) {
            if (AppUrls.isTrusted(origin)) {
                permissions.ask(Permissions.LOCATION, granted -> callback.invoke(origin, granted, false));
            } else {
                callback.invoke(origin, false, false);
            }
        }

        @Override
        public void onPermissionRequest(PermissionRequest request) {
            boolean camera = false;
            for (String resource : request.getResources()) {
                camera |= PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(resource);
            }
            if (!camera || !AppUrls.isTrusted(request.getOrigin().toString())) {
                request.deny();
                return;
            }
            permissions.ask(Permissions.CAMERA, granted -> {
                if (granted) {
                    request.grant(new String[]{PermissionRequest.RESOURCE_VIDEO_CAPTURE});
                } else {
                    request.deny();
                }
            });
        }

        @Override
        public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
            answerFiles(null); // an earlier question that was never answered
            fileCallback = callback;
            cameraUri = null;
            // capture="user" and capture="environment": attendance photos. They come from the camera and from nowhere else.
            cameraOnly = params.isCaptureEnabled();
            if (cameraOnly) {
                permissions.ask(Permissions.CAMERA, granted -> {
                    if (granted) {
                        launch(cameraIntent());
                    } else {
                        answerFiles(null);
                    }
                });
            } else if (acceptsImages(params)) {
                permissions.ask(Permissions.CAMERA, granted -> chooseFile(params, granted));
            } else {
                chooseFile(params, false);
            }
            return true;
        }
    }

    private static boolean acceptsImages(WebChromeClient.FileChooserParams params) {
        for (String type : params.getAcceptTypes()) {
            if (type != null && type.contains("image")) {
                return true;
            }
        }
        return false;
    }

    private void chooseFile(WebChromeClient.FileChooserParams params, boolean withCamera) {
        Intent chooser = Intent.createChooser(params.createIntent(), getString(R.string.choose_file));
        Intent camera = withCamera ? cameraIntent() : null;
        if (camera != null) {
            chooser.putExtra(Intent.EXTRA_INITIAL_INTENTS, new Intent[]{camera});
        }
        launch(chooser);
    }

    private void launch(@Nullable Intent intent) {
        if (intent != null) {
            try {
                fileLauncher.launch(intent);
                return;
            } catch (ActivityNotFoundException e) {
                // said below
            }
        }
        answerFiles(null);
        Toast.makeText(this, cameraOnly ? R.string.no_camera_app : R.string.no_file_app, Toast.LENGTH_LONG).show();
    }

    private void answerFiles(@Nullable Uri[] files) {
        ValueCallback<Uri[]> callback = fileCallback;
        fileCallback = null;
        if (callback != null) {
            callback.onReceiveValue(files);
        }
    }

    @Nullable
    private Intent cameraIntent() {
        try {
            File photo = File.createTempFile("photo_", ".jpg", getCacheDir());
            cameraUri = FileProvider.getUriForFile(this, getPackageName() + ".fileprovider", photo);
        } catch (IOException e) {
            return null;
        }
        return new Intent(MediaStore.ACTION_IMAGE_CAPTURE)
                .putExtra(MediaStore.EXTRA_OUTPUT, cameraUri)
                .addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
    }

    private void download(String url, String agent, String disposition, String type) {
        if (!AppUrls.isTrusted(url)) { // blob: and data: are saved by the page itself, see native_app.js
            if (URLUtil.isNetworkUrl(url)) {
                openOutside(Uri.parse(url));
            }
            return;
        }
        try {
            String name = FileSaver.cleanName(URLUtil.guessFileName(url, disposition, type));
            DownloadManager.Request request = new DownloadManager.Request(Uri.parse(url))
                    .setMimeType(FileSaver.cleanType(type))
                    .addRequestHeader("Cookie", CookieManager.getInstance().getCookie(url))
                    .addRequestHeader("User-Agent", agent)
                    .setTitle(name)
                    .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                request.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
            } else {
                request.setDestinationInExternalFilesDir(this, Environment.DIRECTORY_DOWNLOADS, name);
            }
            ((DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE)).enqueue(request);
            Toast.makeText(this, getString(R.string.downloading, name), Toast.LENGTH_SHORT).show();
        } catch (RuntimeException e) { // the download service is switched off
            Toast.makeText(this, R.string.download_failed, Toast.LENGTH_LONG).show();
        }
    }

    // ── What the page asks for, see AppBridge ───────────────────────────

    void askForNotifications() {
        permissions.askForNotifications(() -> run("window.ftApp && ftApp.register()"));
    }

    void tick() {
        webView.performHapticFeedback(Build.VERSION.SDK_INT >= Build.VERSION_CODES.M
                ? HapticFeedbackConstants.CONTEXT_CLICK : HapticFeedbackConstants.VIRTUAL_KEY);
    }

    void print(@Nullable String title) {
        String name = title == null || title.trim().isEmpty() ? getString(R.string.appName) : title;
        ((PrintManager) getSystemService(Context.PRINT_SERVICE))
                .print(name, webView.createPrintDocumentAdapter(name), new PrintAttributes.Builder().build());
    }

    void offerToOpen(FileSaver.Saved file) {
        if (isFinishing() || isDestroyed()) {
            return;
        }
        new AlertDialog.Builder(this)
                .setTitle(R.string.file_saved)
                .setMessage(file.name)
                .setPositiveButton(R.string.open, (dialog, button) -> {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW).setDataAndType(file.uri, file.type)
                                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION));
                    } catch (ActivityNotFoundException e) {
                        Toast.makeText(this, R.string.no_app_for_file, Toast.LENGTH_LONG).show();
                    }
                })
                .setNegativeButton(R.string.close, null)
                .show();
    }

    @SuppressLint("MissingPermission") // asked by areNotificationsEnabled
    void showNotification(String channel, String title, String body, String url) {
        NotificationManagerCompat manager = NotificationManagerCompat.from(this);
        if (!manager.areNotificationsEnabled()) {
            return;
        }
        String target = AppUrls.resolve(url);
        int id = (int) (System.currentTimeMillis() & 0x7FFFFFFF);
        Intent intent = new Intent(this, MainActivity.class)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP)
                .putExtra(EXTRA_URL, target != null ? target : AppUrls.HOME);
        manager.notify(id, new NotificationCompat.Builder(this, channel)
                .setSmallIcon(R.drawable.ic_notification_icon)
                .setContentTitle(title != null && !title.isEmpty() ? title : getString(R.string.appName))
                .setContentText(body)
                .setStyle(new NotificationCompat.BigTextStyle().bigText(body))
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setAutoCancel(true)
                .setContentIntent(PendingIntent.getActivity(this, id, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE))
                .build());
    }

    // ── Life of the window ──────────────────────────────────────────────

    private void registerNetworkCallback() {
        connectivityManager = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
        networkCallback = new ConnectivityManager.NetworkCallback() {
            @Override
            public void onAvailable(@NonNull Network network) {
                mainHandler.post(() -> {
                    if (offline && !isDestroyed() && AppUrls.isProblemPage(webView.getUrl())) {
                        retry();
                    }
                });
            }
        };
        try {
            connectivityManager.registerNetworkCallback(
                    new NetworkRequest.Builder().addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET).build(), networkCallback);
        } catch (RuntimeException e) { // too many callbacks on some phones; the button still works
            networkCallback = null;
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        visible = new WeakReference<>(this);
    }

    @Override
    protected void onPause() {
        visible.clear();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    protected void onSaveInstanceState(@NonNull Bundle outState) {
        super.onSaveInstanceState(outState);
        outState.putString(STATE_LAST_FAILED_URL, lastFailedUrl);
        webView.saveState(outState);
    }

    @Override
    protected void onDestroy() {
        if (networkCallback != null) {
            connectivityManager.unregisterNetworkCallback(networkCallback);
        }
        mainHandler.removeCallbacksAndMessages(null);
        webView.destroy();
        super.onDestroy();
    }
}
