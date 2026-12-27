package bd.com.athome.attendence.twa;

import android.content.Context;
import android.util.AttributeSet;
import android.view.MotionEvent;
import android.webkit.WebView;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout;

/**
 * Pull to refresh for a page that scrolls inside itself. The WebView only knows its own scroll position, so at every touch the page
 * says whether the touched part is at its top and no dialog is open (native_app.js). Until it has said yes, nothing is pulled.
 */
public class AppRefreshLayout extends SwipeRefreshLayout {
    private volatile boolean allowed;
    private boolean touchStarts;
    private WebView webView;

    public AppRefreshLayout(@NonNull Context context, @Nullable AttributeSet attributes) {
        super(context, attributes);
    }

    void setWebView(WebView view) {
        webView = view;
    }

    /** From the bridge, on its own thread. */
    void allow(boolean yes) {
        allowed = yes;
    }

    @Override
    public boolean onInterceptTouchEvent(MotionEvent event) {
        // The parent class has to see where the finger went down, or it ignores the rest. The answer of the page comes a moment later.
        touchStarts = event.getActionMasked() == MotionEvent.ACTION_DOWN;
        if (touchStarts) {
            allowed = webView != null && AppUrls.isProblemPage(webView.getUrl());
        }
        try {
            return super.onInterceptTouchEvent(event);
        } finally {
            touchStarts = false;
        }
    }

    @Override
    public boolean canChildScrollUp() {
        return webView == null || webView.getScrollY() > 0 || !(allowed || touchStarts);
    }
}
