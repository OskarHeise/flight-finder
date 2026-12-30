package it.flightfinder.mobile;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.WindowInsets;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;
import android.widget.FrameLayout;

import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.util.Collections;
import java.util.HashMap;
import java.util.Map;

public final class MainActivity extends Activity {
    private static final String HOST = "appassets.androidplatform.net";
    private static final String CSP = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            + "img-src 'self' data:; font-src 'self'; connect-src 'self'; worker-src 'self'; "
            + "base-uri 'none'; form-action 'none'";
    private static final Map<String, String> ASSET_HEADERS = new HashMap<>();
    static {
        ASSET_HEADERS.put("Content-Security-Policy", CSP);
        ASSET_HEADERS.put("X-Content-Type-Options", "nosniff");
    }

    private WebView web;
    private FlightApi api;

    // The WebView runs the packaged frontend and opens remote links outside the app.
    @SuppressLint("SetJavaScriptEnabled")
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        web = new WebView(this);
        api = new FlightApi(this, web.getSettings().getUserAgentString(), this::sendResponse);

        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(false);
        if (BuildConfig.DEBUG) WebView.setWebContentsDebuggingEnabled(true);
        web.addJavascriptInterface(new AndroidBridge(), "FlightFinderNative");
        web.setWebViewClient(new WebViewClient() {
            @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri target = request.getUrl();
                if (!isLocal(target)) return missing();
                return serveAsset(target.getPath());
            }

            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri target = request.getUrl();
                if (isLocal(target)) return !"/".equals(target.getPath());
                if (request.isForMainFrame() && request.hasGesture()) openExternal(target.toString());
                return true;
            }
        });

        web.setBackgroundColor(Color.rgb(245, 249, 252));
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.rgb(245, 249, 252));
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                android.graphics.Insets edges = insets.getInsets(
                        WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(root);
        web.loadUrl("https://" + HOST + "/");
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(0, this::goBack);
        }
    }

    // Legacy fallback. API 33 and later use the registered OnBackInvokedCallback.
    @SuppressLint("GestureBackNavigation")
    @Override public void onBackPressed() {
        goBack();
    }

    private void goBack() {
        web.evaluateJavascript("window.FlightFinderAndroid?.goBack() === true", result -> {
            if ("true".equals(result)) return;
            if (web.canGoBack()) web.goBack();
            else finish();
        });
    }

    @Override protected void onDestroy() {
        api.close();
        web.removeJavascriptInterface("FlightFinderNative");
        web.destroy();
        super.onDestroy();
    }

    private static boolean isLocal(Uri uri) {
        return "https".equals(uri.getScheme()) && HOST.equals(uri.getHost()) && uri.getPort() == -1;
    }

    private WebResourceResponse serveAsset(String path) {
        if (path == null) return missing();
        String asset;
        if (path.equals("/")) asset = "index.html";
        else if (path.equals("/api/airports")) asset = "airports.json";
        else if (path.matches("/static/[A-Za-z0-9_./-]+") && !path.contains("..")) asset = path.substring(1);
        else return missing();

        try {
            InputStream stream = getAssets().open(asset);
            String extension = asset.substring(asset.lastIndexOf('.') + 1);
            String mime = switch (extension) {
                case "html" -> "text/html";
                case "js" -> "text/javascript";
                case "css" -> "text/css";
                case "json" -> "application/json";
                case "woff2" -> "font/woff2";
                case "webp" -> "image/webp";
                case "png" -> "image/png";
                case "svg" -> "image/svg+xml";
                default -> "text/plain";
            };
            boolean binary = mime.startsWith("image/") || mime.startsWith("font/");
            return new WebResourceResponse(mime, binary ? null : "UTF-8", 200, "OK",
                    ASSET_HEADERS, stream);
        } catch (IOException ignored) {
            return missing();
        }
    }

    private static WebResourceResponse missing() {
        return new WebResourceResponse("text/plain", "UTF-8", 404, "Not Found",
                Collections.emptyMap(), new ByteArrayInputStream(new byte[0]));
    }

    private void sendResponse(String id, int status, String body) {
        runOnUiThread(() -> {
            if (isDestroyed() || isFinishing()) return;
            web.evaluateJavascript("window.FlightFinderAndroid?.receive("
                    + JSONObject.quote(id) + "," + status + "," + JSONObject.quote(body) + ")", null);
        });
    }

    private void openExternal(String link) {
        try {
            URI uri = URI.create(link);
            if (!"https".equalsIgnoreCase(uri.getScheme()) && !"http".equalsIgnoreCase(uri.getScheme())) return;
            if (uri.getHost() == null) return;
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(uri.toString())));
        } catch (ActivityNotFoundException e) {
            Toast.makeText(this, "Nessun browser disponibile.", Toast.LENGTH_SHORT).show();
        } catch (IllegalArgumentException ignored) {
            // Ignore URLs Android cannot open.
        }
    }

    public final class AndroidBridge {
        @JavascriptInterface public void request(String id, String path, String method, String payload, String key) {
            api.request(id, path, method, payload, key);
        }

        @JavascriptInterface public void cancel(String id) {
            api.cancel(id);
        }

        @JavascriptInterface public void openLink(String url) {
            runOnUiThread(() -> openExternal(url));
        }
    }
}
