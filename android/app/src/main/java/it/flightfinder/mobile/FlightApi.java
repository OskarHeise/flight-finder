package it.flightfinder.mobile;

import android.content.Context;
import android.util.Log;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Pattern;

public final class FlightApi {
    interface Receiver { void send(String id, int status, String body); }

    private static final Pattern GET = Pattern.compile(
            "/api/(?:health|searches(?:/[a-zA-Z0-9_-]+(?:/reusable|\\?[a-zA-Z0-9_%&=+.-]+)?)?)");
    private static final Pattern POST = Pattern.compile(
            "/api/(?:estimate|searches(?:/[a-zA-Z0-9_-]+/(?:cancel|resume|use-cache))?)");
    private static final String TAG = "FlightFinder";
    private static PyObject engine;

    private final Context context;
    private final String userAgent;
    private final Receiver receiver;
    private final ExecutorService commands = Executors.newSingleThreadExecutor();
    private final Set<String> active = ConcurrentHashMap.newKeySet();

    FlightApi(Context context, String userAgent, Receiver receiver) {
        this.context = context.getApplicationContext();
        this.userAgent = userAgent;
        this.receiver = receiver;
        commands.execute(() -> {
            try {
                engine();
            } catch (RuntimeException error) {
                Log.e(TAG, "Cannot start search engine", error);
            }
        });
    }

    private PyObject engine() {
        return engine(context, userAgent);
    }

    private static synchronized PyObject engine(Context context, String userAgent) {
        if (engine == null) {
            if (!Python.isStarted()) Python.start(new AndroidPlatform(context));
            PyObject module = Python.getInstance().getModule("mobile_engine");
            module.callAttr("start", context.getFilesDir().getAbsolutePath(), userAgent);
            engine = module;
        }
        return engine;
    }

    synchronized void request(String id, String path, String method, String payload, String key) {
        if (commands.isShutdown() || id == null) return;
        if (path == null || path.length() > 1024 || payload == null || payload.length() > 65536
                || key == null || !key.matches("[a-zA-Z0-9-]{0,64}")
                || !validEndpoint(path, method)) {
            receiver.send(id, 0, "Richiesta non valida.");
            return;
        }
        if (!active.add(id)) return;
        commands.execute(() -> {
            if (!active.contains(id)) return;
            try {
                engine().callAttr("submit", id, path, method, payload, key, this);
            } catch (RuntimeException error) {
                Log.e(TAG, "Embedded API unavailable", error);
                deliver(id, 0, "Impossibile avviare il motore di ricerca sul dispositivo.");
            }
        });
    }

    private static boolean validEndpoint(String path, String method) {
        return ("GET".equals(method) && GET.matcher(path).matches())
                || ("POST".equals(method) && POST.matcher(path).matches());
    }

    public void deliver(String id, int status, String body) {
        if (active.remove(id)) receiver.send(id, status, body);
    }

    synchronized void cancel(String id) {
        if (id == null || commands.isShutdown() || !active.remove(id)) return;
        commands.execute(() -> engine().callAttr("cancel", id));
    }

    synchronized void close() {
        for (String id : active) cancel(id);
        commands.shutdown();
    }
}
