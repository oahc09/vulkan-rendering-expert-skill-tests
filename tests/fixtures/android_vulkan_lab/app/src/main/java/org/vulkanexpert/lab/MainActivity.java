package org.vulkanexpert.lab;

import android.app.Activity;
import android.content.Intent;
import android.os.Build;
import android.os.Bundle;
import android.os.Trace;
import android.util.Log;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.WindowInsets;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Surface lifecycle owner for the Vulkan lab.
 *
 * One render worker runs one native session per surface generation:
 * offscreen diagnostic, then a swapchain present loop until stopped.
 * Generation invalidation (pause, surfaceDestroyed, zero-size
 * surfaceChanged, destroy) requests a native stop AND waits, bounded, for
 * the worker to retire the session; it does not merely discard the result.
 * Repeated schedule requests for the same surface/extent are coalesced, a
 * size change resizes the running session (swapchain recreation in native),
 * and only a new surface identity starts a new generation. This mirrors
 * decideSchedule() in presentation_state.h, which is host-tested; Java
 * cannot include that header, so keep the two decisions in sync.
 */
public final class MainActivity extends Activity implements SurfaceHolder.Callback {
    private static final String TAG = "V22VulkanLab";
    private static final ExecutorService WORKER = Executors.newSingleThreadExecutor();
    private static final AtomicLong GENERATIONS = new AtomicLong();
    private static final long STOP_WAIT_SECONDS = 10;
    private static final boolean NATIVE_AVAILABLE = loadNativeLibrary();

    private static boolean loadNativeLibrary() {
        try {
            System.loadLibrary("vulkan_android_lab");
            return true;
        } catch (UnsatisfiedLinkError error) {
            // Degrade to a visible failure instead of crashing the Activity
            // class load; no native session is ever scheduled.
            Log.e(TAG, "native_library_unavailable", error);
            return false;
        }
    }

    private TextView status;
    private Surface currentSurface;
    private int currentWidth;
    private int currentHeight;
    private boolean resumed;
    private int presentFrames;  // 0 = present until stopped.
    private volatile long activeGeneration;

    // Running-session identity, main thread only.
    private Future<?> sessionFuture;
    private long sessionGeneration;
    private int sessionSurfaceIdentity;
    private int sessionWidth;
    private int sessionHeight;

    private static native String nativeStart(Surface surface, String shaderPath,
                                             long generation, int presentFrames);
    private static native void nativeRequestStop(long generation);
    private static native void nativeResize(long generation, int width, int height);

    @Override
    public void onCreate(Bundle state) {
        super.onCreate(state);
        Intent intent = getIntent();
        presentFrames = intent == null ? 0 : intent.getIntExtra("present_frames", 0);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        int inset = Math.round(16 * getResources().getDisplayMetrics().density);
        layout.setOnApplyWindowInsetsListener((view, window) -> {
            if (Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets bars = window.getInsets(
                    WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                view.setPadding(inset + bars.left, inset + bars.top,
                                inset + bars.right, inset + bars.bottom);
            } else {
                view.setPadding(inset + window.getSystemWindowInsetLeft(),
                                inset + window.getSystemWindowInsetTop(),
                                inset + window.getSystemWindowInsetRight(),
                                inset + window.getSystemWindowInsetBottom());
            }
            return window;
        });
        status = new TextView(this);
        status.setText(NATIVE_AVAILABLE ? "Waiting for Android Surface"
                                        : "FAIL: native Vulkan library unavailable");
        layout.addView(status, new LinearLayout.LayoutParams(-1, -2));

        SurfaceView view = new SurfaceView(this);
        view.getHolder().addCallback(this);
        layout.addView(view, new LinearLayout.LayoutParams(-1, 0, 1));
        setContentView(layout);
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        Log.i(TAG, "activity_resume");
        schedule();
    }

    @Override
    protected void onPause() {
        resumed = false;
        invalidate("activity_pause");
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        invalidate("activity_destroy");
        super.onDestroy();
    }

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        Log.i(TAG, "surface_created");
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
        Log.i(TAG, "surface_changed width=" + width + " height=" + height);
        if (width <= 0 || height <= 0) {
            // Zero-size surface retires the generation exactly like
            // surfaceDestroyed; stale results must not stay on screen.
            currentSurface = null;
            currentWidth = 0;
            currentHeight = 0;
            invalidate("surface_zero_size");
            return;
        }
        currentSurface = holder.getSurface();
        currentWidth = width;
        currentHeight = height;
        schedule();
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        currentSurface = null;
        currentWidth = 0;
        currentHeight = 0;
        invalidate("surface_destroyed");
    }

    private boolean sessionRunning() {
        return sessionFuture != null && !sessionFuture.isDone();
    }

    /**
     * Retire the active generation: request native stop and wait (bounded)
     * for the worker to finish teardown, so no native code touches the
     * surface after surfaceDestroyed/onPause returns.
     */
    private void invalidate(String reason) {
        long previous = activeGeneration;
        activeGeneration = 0;
        Log.i(TAG, reason + " invalidated_generation=" + previous);
        if (!sessionRunning()) {
            sessionFuture = null;
            return;
        }
        long generation = sessionGeneration;
        if (NATIVE_AVAILABLE) {
            nativeRequestStop(generation);
        }
        long started = System.nanoTime();
        String outcome;
        try {
            sessionFuture.get(STOP_WAIT_SECONDS, TimeUnit.SECONDS);
            outcome = "stopped";
        } catch (TimeoutException error) {
            // Watchdog bound: native fence/acquire timeouts are shorter than
            // this wait, so a timeout means a wedged driver/session. Log it
            // as a failure; do not pretend retirement happened.
            outcome = "timeout";
            Log.e(TAG, "session_stop_timeout generation=" + generation, error);
        } catch (InterruptedException error) {
            Thread.currentThread().interrupt();
            outcome = "interrupted";
        } catch (ExecutionException error) {
            outcome = "worker_error";
            Log.e(TAG, "session_worker_error generation=" + generation, error);
        }
        long waitedMs = (System.nanoTime() - started) / 1_000_000;
        Log.i(TAG, "session_stop_wait generation=" + generation
                + " result=" + outcome + " waited_ms=" + waitedMs);
        sessionFuture = null;
        sessionGeneration = 0;
    }

    private Path prepareShaders() throws IOException {
        Path directory = getCodeCacheDir().toPath().resolve("v22-shaders");
        Files.createDirectories(directory);
        String[] names = getAssets().list("shaders");
        if (names == null || names.length == 0) {
            throw new IOException("APK is missing lab shaders");
        }
        for (String name : names) {
            try (InputStream source = getAssets().open("shaders/" + name)) {
                Files.copy(source, directory.resolve(name), StandardCopyOption.REPLACE_EXISTING);
            }
        }
        return directory;
    }

    private void schedule() {
        if (!NATIVE_AVAILABLE || !resumed || currentSurface == null
                || !currentSurface.isValid()
                || currentWidth <= 0 || currentHeight <= 0) {
            return;
        }
        int identity = System.identityHashCode(currentSurface);
        if (sessionRunning()) {
            if (identity == sessionSurfaceIdentity) {
                if (currentWidth == sessionWidth && currentHeight == sessionHeight) {
                    Log.i(TAG, "schedule_coalesced generation=" + sessionGeneration);
                    return;
                }
                sessionWidth = currentWidth;
                sessionHeight = currentHeight;
                Log.i(TAG, "schedule_resize generation=" + sessionGeneration
                        + " width=" + currentWidth + " height=" + currentHeight);
                nativeResize(sessionGeneration, currentWidth, currentHeight);
                return;
            }
            // New surface identity while an old session runs: retire it
            // (stop + bounded wait) before starting the new generation.
            invalidate("surface_replaced");
        }
        Surface surface = currentSurface;
        int width = currentWidth;
        int height = currentHeight;
        long generation = GENERATIONS.incrementAndGet();
        activeGeneration = generation;
        sessionGeneration = generation;
        sessionSurfaceIdentity = identity;
        sessionWidth = width;
        sessionHeight = height;
        status.setText("Running Vulkan diagnostic and swapchain present");
        Log.i(TAG, "run_scheduled generation=" + generation
                + " width=" + width + " height=" + height
                + " present_frames=" + presentFrames);
        sessionFuture = WORKER.submit(() -> runSession(surface, generation));
    }

    private void runSession(Surface surface, long generation) {
        String result;
        Trace.beginSection("V22 Vulkan session");
        try {
            if (activeGeneration != generation || !surface.isValid()) {
                Log.i(TAG, "stale_before_native generation=" + generation);
                return;
            }
            Path shaders = prepareShaders();
            if (activeGeneration != generation || !surface.isValid()) {
                Log.i(TAG, "stale_before_native generation=" + generation);
                return;
            }
            result = nativeStart(surface, shaders.toString(), generation, presentFrames);
            if (result == null) {
                // Null means a pending JNI exception or unavailable surface;
                // never apply it to the UI as a normal result.
                Log.e(TAG, "native_result_null generation=" + generation);
                result = "FAIL: native session returned no result; see logcat";
            }
        } catch (IOException | RuntimeException | UnsatisfiedLinkError error) {
            Log.e(TAG, "run_error generation=" + generation, error);
            result = "FAIL: diagnostic setup; see logcat";
        } finally {
            Trace.endSection();
        }
        String completed = result;
        runOnUiThread(() -> {
            if (activeGeneration != generation) {
                Log.i(TAG, "stale_result_discarded generation=" + generation);
                return;
            }
            status.setText(completed);
            Log.i(TAG, "result_applied generation=" + generation + " result=" + completed);
        });
    }
}
