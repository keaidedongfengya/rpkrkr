package org.renpy.android;

import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.view.Gravity;
import android.view.View;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebResourceError;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

import java.io.IOException;
import java.io.InputStream;
import java.util.concurrent.ConcurrentLinkedQueue;

public final class RuffleOverlay {
    private static final String HOST = "rpkrkr-ruffle.invalid";
    private static final String PLAYER = "https://" + HOST + "/native.html";
    private final PythonSDLActivity activity;
    private final ConcurrentLinkedQueue<String> events = new ConcurrentLinkedQueue<>();
    private final View.OnLayoutChangeListener resize = (view, l, t, r, b, oldL, oldT, oldR, oldB) -> layout();
    private final String openArguments;
    private volatile boolean closed;
    // WebView and placement state are confined to the UI thread.
    private WebView web;
    private FrameLayout parent;
    private boolean ready, playing, visible;
    private int x, y, width, height, viewportWidth = 1, viewportHeight = 1;

    public static boolean available() {
        PythonSDLActivity activity = PythonSDLActivity.mActivity;
        if (activity == null || activity.mFrameLayout == null) return false;
        if (Build.VERSION.SDK_INT >= 26 && WebView.getCurrentWebViewPackage() == null) return false;
        try (InputStream page = activity.getAssets().open("rpkrkr-ruffle/native.html")) {
            return page.read() >= 0;
        } catch (IOException e) {
            return false;
        }
    }

    public RuffleOverlay(String openArguments) {
        this.openArguments = openArguments;
        activity = PythonSDLActivity.mActivity;
        activity.runOnUiThread(this::create);
    }

    private void create() {
        if (closed) return;
        try {
            parent = activity.mFrameLayout;
            web = new WebView(activity);
            web.setBackgroundColor(Color.TRANSPARENT);
            web.setVisibility(View.INVISIBLE);
            web.getSettings().setJavaScriptEnabled(true);
            web.getSettings().setMediaPlaybackRequiresUserGesture(false);
            web.getSettings().setAllowFileAccess(false);
            web.getSettings().setAllowContentAccess(false);
            web.addJavascriptInterface(new Events(), "rpkrkrHost");
            web.setWebViewClient(new WebViewClient() {
                @Override
                public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                    return true;
                }

                @Override
                public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                    Uri uri = request.getUrl();
                    String path = uri.getPath();
                    if (!"https".equals(uri.getScheme()) || !HOST.equals(uri.getHost()) || path == null || path.length() < 2)
                        return emptyResponse();
                    String name = path.substring(1);
                    if (!name.matches("[A-Za-z0-9._-]+")) return emptyResponse();
                    String mime = name.endsWith(".wasm") ? "application/wasm"
                        : name.endsWith(".js") ? "text/javascript" : "text/html";
                    try {
                        return new WebResourceResponse(mime, name.endsWith(".wasm") ? null : "UTF-8",
                                activity.getAssets().open("rpkrkr-ruffle/" + name));
                    } catch (IOException e) {
                        return emptyResponse();
                    }
                }

                @Override
                public void onPageFinished(WebView view, String url) {
                    if (closed || ready || !PLAYER.equals(url)) return;
                    ready = true;
                    evaluate("window.rpkrkrNative.open(..." + openArguments + ")");
                    evaluate("window.rpkrkrNative.play(" + playing + ")");
                }

                @Override
                public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                    if (!closed && request.isForMainFrame())
                        events.add("[\"error\",\"Cannot load the Android Ruffle page\"]");
                }
            });
            parent.addView(web, new FrameLayout.LayoutParams(1, 1, Gravity.TOP | Gravity.LEFT));
            parent.addOnLayoutChangeListener(resize);
            web.loadUrl(PLAYER);
        } catch (RuntimeException e) {
            events.add("[\"error\",\"Cannot create the Android WebView\"]");
            destroy();
        }
    }

    private static WebResourceResponse emptyResponse() {
        return new WebResourceResponse("text/plain", "UTF-8", null);
    }

    private void evaluate(String script) {
        if (ready && web != null) web.evaluateJavascript(script, null);
    }

    public void play(boolean value) {
        activity.runOnUiThread(() -> {
            playing = value;
            evaluate("window.rpkrkrNative.play(" + value + ")");
        });
    }

    public void position(int x, int y, int width, int height, int vw, int vh, boolean visible) {
        activity.runOnUiThread(() -> {
            this.x = x;
            this.y = y;
            this.width = width;
            this.height = height;
            viewportWidth = Math.max(1, vw);
            viewportHeight = Math.max(1, vh);
            this.visible = visible;
            layout();
        });
    }

    private void layout() {
        if (web == null || parent == null) return;
        float scale = Math.min((float) parent.getWidth() / viewportWidth,
                               (float) parent.getHeight() / viewportHeight);
        FrameLayout.LayoutParams bounds = (FrameLayout.LayoutParams) web.getLayoutParams();
        int w = Math.max(1, Math.round(width * scale)), h = Math.max(1, Math.round(height * scale));
        int left = Math.round((parent.getWidth() - viewportWidth * scale) / 2 + x * scale);
        int top = Math.round((parent.getHeight() - viewportHeight * scale) / 2 + y * scale);
        if (w != bounds.width || h != bounds.height || left != bounds.leftMargin || top != bounds.topMargin) {
            bounds.width = w;
            bounds.height = h;
            bounds.leftMargin = left;
            bounds.topMargin = top;
            web.setLayoutParams(bounds);
        }
        web.setVisibility(visible && scale > 0 && width > 0 && height > 0 ? View.VISIBLE : View.INVISIBLE);
    }

    public String poll() {
        return events.poll();
    }

    public void close() {
        closed = true;
        activity.runOnUiThread(this::destroy);
    }

    private void destroy() {
        if (web == null) return;
        parent.removeOnLayoutChangeListener(resize);
        parent.removeView(web);
        web.removeJavascriptInterface("rpkrkrHost");
        web.destroy();
        web = null;
    }

    public final class Events {
        @JavascriptInterface
        public void emit(String message) {
            if (!closed) events.add(message);
        }
    }
}
