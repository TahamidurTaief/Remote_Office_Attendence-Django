package bd.com.athome.attendence.twa;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.ActivityNotFoundException;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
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
import android.provider.MediaStore;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
import android.webkit.GeolocationPermissions;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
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
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.NotificationCompat;
import androidx.core.app.NotificationManagerCompat;
import androidx.core.content.ContextCompat;
import androidx.core.content.FileProvider;
import androidx.core.splashscreen.SplashScreen;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout;
import androidx.webkit.WebSettingsCompat;
import androidx.webkit.WebViewFeature;

import java.io.File;
import java.io.IOException;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;

public class MainActivity extends AppCompatActivity {

    public static final String TRUSTED_HOST = "trackme.signtechlimited.com";
    public static final String HOME_URL = "https://" + TRUSTED_HOST + "/staff/home/";
    public static final String OFFLINE_ASSET_URL = "file:///android_asset/offline.html";
    public static final String EXTRA_URL = "extra_url";
    private static final String NOTIFICATION_CHANNEL_ID = "signtech_alerts";
    private static final String STATE_LAST_FAILED_URL = "state_last_failed_url";
    private static final long BACK_PRESS_INTERVAL_MS = 2000L;
    private static final long SPLASH_TIMEOUT_MS = 6000L;

    private SwipeRefreshLayout swipeRefresh;
    private WebView webView;

    private volatile boolean isFirstPageLoaded = false;
    private volatile boolean isShowingOfflinePage = false;
    private volatile String currentTrustedHost = TRUSTED_HOST;
    private String lastFailedUrl = HOME_URL;
    private long lastBackPressedTime = 0L;

    // Redirect loop guard
    private String lastRedirectUrl = "";
    private int redirectCount = 0;
    private long redirectWindowStart = 0L;

    // Pending geolocation permission
    private String pendingGeoOrigin;
    private GeolocationPermissions.Callback pendingGeoCallback;

    // Pending WebRTC / camera permission
    private PermissionRequest pendingWebPermissionRequest;

    // File chooser state
    private ValueCallback<Uri[]> filePathCallback;
    private WebChromeClient.FileChooserParams pendingFileChooserParams;
    private Uri cameraImageUri;

    // Network monitoring
    private ConnectivityManager connectivityManager;
    private ConnectivityManager.NetworkCallback networkCallback;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private final ActivityResultLauncher<String[]> geoPermissionLauncher =
            registerForActivityResult(new ActivityResultContracts.RequestMultiplePermissions(), result -> {
                if (pendingGeoCallback != null && pendingGeoOrigin != null) {
                    boolean granted = Boolean.TRUE.equals(result.get(Manifest.permission.ACCESS_FINE_LOCATION))
                            || Boolean.TRUE.equals(result.get(Manifest.permission.ACCESS_COARSE_LOCATION));
                    pendingGeoCallback.invoke(pendingGeoOrigin, granted, false);
                }
                pendingGeoOrigin = null;
                pendingGeoCallback = null;
            });

    private final ActivityResultLauncher<String> cameraWebPermissionLauncher =
            registerForActivityResult(new ActivityResultContracts.RequestPermission(), granted -> {
                if (pendingWebPermissionRequest != null) {
                    if (Boolean.TRUE.equals(granted)) {
                        pendingWebPermissionRequest.grant(pendingWebPermissionRequest.getResources());
                    } else {
                        pendingWebPermissionRequest.deny();
                    }
                    pendingWebPermissionRequest = null;
                }
            });

    private final ActivityResultLauncher<String> cameraFilePermissionLauncher =
            registerForActivityResult(new ActivityResultContracts.RequestPermission(), granted -> {
                if (filePathCallback != null && pendingFileChooserParams != null) {
                    launchFileChooserIntent(pendingFileChooserParams, Boolean.TRUE.equals(granted));
                }
                pendingFileChooserParams = null;
            });

    private final ActivityResultLauncher<Intent> fileChooserLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                if (filePathCallback == null) {
                    return;
                }
                Uri[] results = null;
                if (result.getResultCode() == Activity.RESULT_OK) {
                    Intent data = result.getData();
                    if (data != null && (data.getData() != null || data.getClipData() != null)) {
                        results = WebChromeClient.FileChooserParams.parseResult(result.getResultCode(), data);
                    } else if (cameraImageUri != null) {
                        results = new Uri[]{cameraImageUri};
                    }
                }
                filePathCallback.onReceiveValue(results);
                filePathCallback = null;
                cameraImageUri = null;
            });

    private final ActivityResultLauncher<String> notificationPermissionLauncher =
            registerForActivityResult(new ActivityResultContracts.RequestPermission(), granted -> {
                // App continues normally regardless of notification permission decision
            });

    @Override
    protected void onCreate(@Nullable Bundle savedInstanceState) {
        SplashScreen splashScreen = SplashScreen.installSplashScreen(this);
        super.onCreate(savedInstanceState);

        splashScreen.setKeepOnScreenCondition(() -> !isFirstPageLoaded);
        mainHandler.postDelayed(() -> isFirstPageLoaded = true, SPLASH_TIMEOUT_MS);

        setContentView(R.layout.activity_main);
        configureSystemBars();
        createNotificationChannel();
        requestNotificationPermissionIfNeeded();

        swipeRefresh = findViewById(R.id.swipeRefresh);
        webView = findViewById(R.id.webView);

        if (BuildConfig.DEBUG) {
            WebView.setWebContentsDebuggingEnabled(true);
        }

        configureSwipeRefresh();
        configureWebView();
        configureBackNavigation();
        registerNetworkCallback();

        if (savedInstanceState != null) {
            lastFailedUrl = savedInstanceState.getString(STATE_LAST_FAILED_URL, HOME_URL);
            if (webView.restoreState(savedInstanceState) == null || webView.getUrl() == null) {
                webView.loadUrl(resolveInitialUrl(getIntent()));
            }
        } else {
            webView.loadUrl(resolveInitialUrl(getIntent()));
        }
    }

    @Override
    protected void onNewIntent(@NonNull Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        String targetUrl = extractTrustedUrl(intent);
        if (targetUrl != null && webView != null) {
            webView.loadUrl(targetUrl);
        }
    }

    private String resolveInitialUrl(@Nullable Intent intent) {
        String fromIntent = extractTrustedUrl(intent);
        return fromIntent != null ? fromIntent : HOME_URL;
    }

    @Nullable
    private String extractTrustedUrl(@Nullable Intent intent) {
        if (intent == null) {
            return null;
        }
        String extra = intent.getStringExtra(EXTRA_URL);
        if (isTrustedHttpUrl(extra)) {
            return extra;
        }
        Uri data = intent.getData();
        if (data != null && isTrustedHttpUrl(data.toString())) {
            return data.toString();
        }
        return null;
    }

    private boolean isTrustedHttpUrl(@Nullable String url) {
        if (url == null || url.isEmpty()) {
            return false;
        }
        Uri uri = Uri.parse(url);
        String scheme = uri.getScheme();
        String host = uri.getHost();
        return ("https".equalsIgnoreCase(scheme)) && TRUSTED_HOST.equalsIgnoreCase(host);
    }

    private void configureSystemBars() {
        WindowCompat.setDecorFitsSystemWindows(getWindow(), false);
        boolean isDark = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
                == Configuration.UI_MODE_NIGHT_YES;
        int barColor = Color.parseColor(isDark ? "#0F172A" : "#1877F2");
        getWindow().setStatusBarColor(barColor);
        getWindow().setNavigationBarColor(barColor);

        WindowInsetsControllerCompat controller =
                WindowCompat.getInsetsController(getWindow(), getWindow().getDecorView());
        if (controller != null) {
            controller.setAppearanceLightStatusBars(false);
            controller.setAppearanceLightNavigationBars(false);
        }
    }

    private void configureSwipeRefresh() {
        swipeRefresh.setColorSchemeColors(Color.parseColor("#1877F2"));
        swipeRefresh.setOnChildScrollUpCallback((parent, child) -> webView != null && webView.getScrollY() > 0);
        swipeRefresh.setOnRefreshListener(() -> {
            if (webView != null) {
                if (isShowingOfflinePage) {
                    webView.loadUrl(lastFailedUrl != null ? lastFailedUrl : HOME_URL);
                } else {
                    webView.reload();
                }
            }
        });
    }

    @SuppressLint({"SetJavaScriptEnabled", "JavascriptInterface"})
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
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            settings.setSafeBrowsingEnabled(true);
        }

        String defaultUa = settings.getUserAgentString();
        if (defaultUa != null && !defaultUa.contains("SigntechApp/")) {
            settings.setUserAgentString(defaultUa + " SigntechApp/2.0");
        }

        if (WebViewFeature.isFeatureSupported(WebViewFeature.ALGORITHMIC_DARKENING)) {
            WebSettingsCompat.setAlgorithmicDarkeningAllowed(settings, false);
        } else if (WebViewFeature.isFeatureSupported(WebViewFeature.FORCE_DARK)) {
            WebSettingsCompat.setForceDark(settings, WebSettingsCompat.FORCE_DARK_OFF);
        }

        CookieManager cookieManager = CookieManager.getInstance();
        cookieManager.setAcceptCookie(true);
        cookieManager.setAcceptThirdPartyCookies(webView, false);

        webView.addJavascriptInterface(new WebAppInterface(), "AndroidApp");

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (uri == null) {
                    return false;
                }
                String scheme = uri.getScheme();
                String host = uri.getHost();
                if (("https".equalsIgnoreCase(scheme) || "http".equalsIgnoreCase(scheme))
                        && TRUSTED_HOST.equalsIgnoreCase(host)) {
                    if (isRedirectLoop(uri.toString())) {
                        Toast.makeText(MainActivity.this, "Redirect loop detected", Toast.LENGTH_SHORT).show();
                        return true;
                    }
                    return false;
                }
                openExternalUri(uri);
                return true;
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                super.onPageStarted(view, url, favicon);
                if (url != null && url.startsWith(OFFLINE_ASSET_URL)) {
                    isShowingOfflinePage = true;
                    currentTrustedHost = "";
                } else {
                    isShowingOfflinePage = false;
                    Uri uri = url != null ? Uri.parse(url) : null;
                    currentTrustedHost = (uri != null && uri.getHost() != null) ? uri.getHost() : "";
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                isFirstPageLoaded = true;
                if (swipeRefresh != null) {
                    swipeRefresh.setRefreshing(false);
                }
                CookieManager.getInstance().flush();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                super.onReceivedError(view, request, error);
                if (request != null && request.isForMainFrame()) {
                    showOfflinePage(request.getUrl() != null ? request.getUrl().toString() : HOME_URL);
                }
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse errorResponse) {
                super.onReceivedHttpError(view, request, errorResponse);
                if (request != null && request.isForMainFrame() && errorResponse != null && errorResponse.getStatusCode() >= 500) {
                    showOfflinePage(request.getUrl() != null ? request.getUrl().toString() : HOME_URL);
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback callback) {
                boolean hasFine = ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.ACCESS_FINE_LOCATION)
                        == PackageManager.PERMISSION_GRANTED;
                boolean hasCoarse = ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.ACCESS_COARSE_LOCATION)
                        == PackageManager.PERMISSION_GRANTED;
                if (hasFine || hasCoarse) {
                    callback.invoke(origin, true, false);
                } else {
                    pendingGeoOrigin = origin;
                    pendingGeoCallback = callback;
                    geoPermissionLauncher.launch(new String[]{
                            Manifest.permission.ACCESS_FINE_LOCATION,
                            Manifest.permission.ACCESS_COARSE_LOCATION
                    });
                }
            }

            @Override
            public void onPermissionRequest(PermissionRequest request) {
                if (request == null) {
                    return;
                }
                String[] resources = request.getResources();
                boolean needsCamera = false;
                if (resources != null) {
                    for (String res : resources) {
                        if (PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(res)) {
                            needsCamera = true;
                            break;
                        }
                    }
                }
                if (needsCamera) {
                    if (ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.CAMERA)
                            == PackageManager.PERMISSION_GRANTED) {
                        request.grant(resources);
                    } else {
                        pendingWebPermissionRequest = request;
                        cameraWebPermissionLauncher.launch(Manifest.permission.CAMERA);
                    }
                } else {
                    request.deny();
                }
            }

            @Override
            public boolean onShowFileChooser(WebView webView, ValueCallback<Uri[]> filePathCallback, FileChooserParams fileChooserParams) {
                if (MainActivity.this.filePathCallback != null) {
                    MainActivity.this.filePathCallback.onReceiveValue(null);
                }
                MainActivity.this.filePathCallback = filePathCallback;

                boolean wantsImage = fileChooserParams != null && fileChooserParams.isCaptureEnabled();
                if (!wantsImage && fileChooserParams != null && fileChooserParams.getAcceptTypes() != null) {
                    for (String type : fileChooserParams.getAcceptTypes()) {
                        if (type != null && (type.contains("image") || type.equals("*/*"))) {
                            wantsImage = true;
                            break;
                        }
                    }
                }

                if (wantsImage && ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.CAMERA)
                        != PackageManager.PERMISSION_GRANTED) {
                    pendingFileChooserParams = fileChooserParams;
                    cameraFilePermissionLauncher.launch(Manifest.permission.CAMERA);
                    return true;
                }

                launchFileChooserIntent(fileChooserParams, wantsImage);
                return true;
            }
        });

        webView.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String contentDisposition, String mimetype, long contentLength) {
                try {
                    DownloadManager.Request request = new DownloadManager.Request(Uri.parse(url));
                    if (mimetype != null && !mimetype.isEmpty()) {
                        request.setMimeType(mimetype);
                    }
                    String cookies = CookieManager.getInstance().getCookie(url);
                    if (cookies != null) {
                        request.addRequestHeader("Cookie", cookies);
                    }
                    if (userAgent != null) {
                        request.addRequestHeader("User-Agent", userAgent);
                    }
                    String filename = URLUtil.guessFileName(url, contentDisposition, mimetype);
                    request.setTitle(filename);
                    request.setDescription("Downloading report...");
                    request.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                    request.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, filename);

                    DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                    if (dm != null) {
                        dm.enqueue(request);
                        Toast.makeText(MainActivity.this, "Downloading " + filename, Toast.LENGTH_SHORT).show();
                    }
                } catch (Exception e) {
                    openExternalUri(Uri.parse(url));
                }
            }
        });
    }

    private void launchFileChooserIntent(@Nullable WebChromeClient.FileChooserParams params, boolean includeCamera) {
        List<Intent> extraIntents = new ArrayList<>();
        cameraImageUri = null;

        if (includeCamera && ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA)
                == PackageManager.PERMISSION_GRANTED) {
            Intent captureIntent = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            if (captureIntent.resolveActivity(getPackageManager()) != null) {
                File photoFile = createTempImageFile();
                if (photoFile != null) {
                    cameraImageUri = FileProvider.getUriForFile(
                            this,
                            getPackageName() + ".fileprovider",
                            photoFile
                    );
                    captureIntent.putExtra(MediaStore.EXTRA_OUTPUT, cameraImageUri);
                    captureIntent.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
                    extraIntents.add(captureIntent);
                }
            }
        }

        Intent contentIntent;
        if (params != null) {
            contentIntent = params.createIntent();
        } else {
            contentIntent = new Intent(Intent.ACTION_GET_CONTENT);
            contentIntent.addCategory(Intent.CATEGORY_OPENABLE);
            contentIntent.setType("*/*");
        }

        Intent chooser = Intent.createChooser(contentIntent, "Select File");
        if (!extraIntents.isEmpty()) {
            chooser.putExtra(Intent.EXTRA_INITIAL_INTENTS, extraIntents.toArray(new Intent[0]));
        }

        try {
            fileChooserLauncher.launch(chooser);
        } catch (ActivityNotFoundException e) {
            if (filePathCallback != null) {
                filePathCallback.onReceiveValue(null);
                filePathCallback = null;
            }
            Toast.makeText(this, "No file picker available", Toast.LENGTH_SHORT).show();
        }
    }

    @Nullable
    private File createTempImageFile() {
        try {
            String timeStamp = new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date());
            return File.createTempFile("SELFIE_" + timeStamp + "_", ".jpg", getCacheDir());
        } catch (IOException e) {
            return null;
        }
    }

    private boolean isRedirectLoop(String url) {
        long now = System.currentTimeMillis();
        if (url.equals(lastRedirectUrl) && (now - redirectWindowStart) < 2000L) {
            redirectCount++;
            return redirectCount > 10;
        }
        lastRedirectUrl = url;
        redirectWindowStart = now;
        redirectCount = 1;
        return false;
    }

    private void showOfflinePage(String failedUrl) {
        if (failedUrl != null && !failedUrl.startsWith(OFFLINE_ASSET_URL)) {
            lastFailedUrl = failedUrl;
        }
        isShowingOfflinePage = true;
        isFirstPageLoaded = true;
        if (swipeRefresh != null) {
            swipeRefresh.setRefreshing(false);
        }
        String encodedUrl = Uri.encode(lastFailedUrl != null ? lastFailedUrl : HOME_URL);
        webView.loadUrl(OFFLINE_ASSET_URL + "?url=" + encodedUrl);
    }

    private void openExternalUri(Uri uri) {
        try {
            Intent intent = new Intent(Intent.ACTION_VIEW, uri);
            startActivity(intent);
        } catch (ActivityNotFoundException e) {
            Toast.makeText(this, "No app found to open link", Toast.LENGTH_SHORT).show();
        }
    }

    private void configureBackNavigation() {
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                if (webView != null && webView.canGoBack() && !isShowingOfflinePage) {
                    webView.goBack();
                    return;
                }
                long now = System.currentTimeMillis();
                if (now - lastBackPressedTime < BACK_PRESS_INTERVAL_MS) {
                    finish();
                } else {
                    lastBackPressedTime = now;
                    Toast.makeText(MainActivity.this, "Abar back chaple bondho hobe", Toast.LENGTH_SHORT).show();
                }
            }
        });
    }

    private void registerNetworkCallback() {
        connectivityManager = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
        if (connectivityManager == null) {
            return;
        }
        networkCallback = new ConnectivityManager.NetworkCallback() {
            @Override
            public void onAvailable(@NonNull Network network) {
                if (isShowingOfflinePage) {
                    mainHandler.post(() -> {
                        if (isShowingOfflinePage && webView != null) {
                            webView.loadUrl(lastFailedUrl != null ? lastFailedUrl : HOME_URL);
                        }
                    });
                }
            }
        };
        try {
            NetworkRequest request = new NetworkRequest.Builder()
                    .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    .build();
            connectivityManager.registerNetworkCallback(request, networkCallback);
        } catch (Exception ignored) {
        }
    }

    private void createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    NOTIFICATION_CHANNEL_ID,
                    "FieldTrack Alerts",
                    NotificationManager.IMPORTANCE_HIGH
            );
            channel.setDescription("Attendance and shift notifications");
            NotificationManager manager = getSystemService(NotificationManager.class);
            if (manager != null) {
                manager.createNotificationChannel(channel);
            }
        }
    }

    private void requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                    != PackageManager.PERMISSION_GRANTED) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS);
            }
        }
    }

    @Override
    protected void onSaveInstanceState(@NonNull Bundle outState) {
        super.onSaveInstanceState(outState);
        outState.putString(STATE_LAST_FAILED_URL, lastFailedUrl);
        if (webView != null) {
            webView.saveState(outState);
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        CookieManager.getInstance().flush();
    }

    @Override
    protected void onDestroy() {
        if (connectivityManager != null && networkCallback != null) {
            try {
                connectivityManager.unregisterNetworkCallback(networkCallback);
            } catch (Exception ignored) {
            }
        }
        if (webView != null) {
            webView.destroy();
        }
        super.onDestroy();
    }

    public class WebAppInterface {
        @JavascriptInterface
        public void showNotification(String title, String body, String url) {
            if (!TRUSTED_HOST.equalsIgnoreCase(currentTrustedHost)) {
                return;
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                    && ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.POST_NOTIFICATIONS)
                    != PackageManager.PERMISSION_GRANTED) {
                return;
            }

            String targetUrl = HOME_URL;
            if (url != null && !url.trim().isEmpty()) {
                String trimmed = url.trim();
                if (trimmed.startsWith("/") && !trimmed.startsWith("//")) {
                    targetUrl = "https://" + TRUSTED_HOST + trimmed;
                } else if (isTrustedHttpUrl(trimmed)) {
                    targetUrl = trimmed;
                }
            }

            Intent intent = new Intent(MainActivity.this, MainActivity.class);
            intent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            intent.putExtra(EXTRA_URL, targetUrl);

            int notifId = (int) (System.currentTimeMillis() & 0x7FFFFFFF);
            PendingIntent pendingIntent = PendingIntent.getActivity(
                    MainActivity.this,
                    notifId,
                    intent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
            );

            NotificationCompat.Builder builder = new NotificationCompat.Builder(MainActivity.this, NOTIFICATION_CHANNEL_ID)
                    .setSmallIcon(R.drawable.ic_notification_icon)
                    .setContentTitle(title != null && !title.isEmpty() ? title : "Signtech Track")
                    .setContentText(body != null ? body : "")
                    .setPriority(NotificationCompat.PRIORITY_HIGH)
                    .setAutoCancel(true)
                    .setContentIntent(pendingIntent);

            try {
                NotificationManagerCompat.from(MainActivity.this).notify(notifId, builder.build());
            } catch (SecurityException ignored) {
            }
        }

        @JavascriptInterface
        public String getAppVersion() {
            return BuildConfig.VERSION_NAME;
        }

        @JavascriptInterface
        public void retryLastUrl() {
            mainHandler.post(() -> {
                if (webView != null) {
                    webView.loadUrl(lastFailedUrl != null ? lastFailedUrl : HOME_URL);
                }
            });
        }
    }
}
