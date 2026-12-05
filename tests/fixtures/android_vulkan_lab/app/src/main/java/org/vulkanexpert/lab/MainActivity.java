package org.vulkanexpert.lab;

import android.app.Activity;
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
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;

public final class MainActivity extends Activity implements SurfaceHolder.Callback {
    private static final String TAG = "V22VulkanLab";
    private static final ExecutorService WORKER = Executors.newSingleThreadExecutor();
    private static final AtomicLong GENERATIONS = new AtomicLong();

    static {
        System.loadLibrary("vulkan_android_lab");
    }

    private TextView status;
    private Surface currentSurface;
    private boolean resumed;
    private volatile long activeGeneration;

    private static native String nativeRun(Surface surface, String shaderPath, long generation);

    @Override
    public void onCreate(Bundle state) {
        super.onCreate(state);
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
        status.setText("Waiting for Android Surface");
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
        currentSurface = width > 0 && height > 0 ? holder.getSurface() : null;
        Log.i(TAG, "surface_changed width=" + width + " height=" + height);
        schedule();
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        currentSurface = null;
        invalidate("surface_destroyed");
    }

    private void invalidate(String reason) {
        long previous = activeGeneration;
        activeGeneration = 0;
        Log.i(TAG, reason + " invalidated_generation=" + previous);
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
        if (!resumed || currentSurface == null || !currentSurface.isValid()) {
            return;
        }
        Surface surface = currentSurface;
        long generation = GENERATIONS.incrementAndGet();
        activeGeneration = generation;
        status.setText("Running offscreen Vulkan diagnostic");
        Log.i(TAG, "run_scheduled generation=" + generation);

        WORKER.execute(() -> {
            if (activeGeneration != generation) {
                Log.i(TAG, "stale_queued generation=" + generation);
                return;
            }
            String result;
            Trace.beginSection("V22 Vulkan diagnostic");
            try {
                Path shaders = prepareShaders();
                if (activeGeneration != generation || !surface.isValid()) {
                    Log.i(TAG, "stale_before_native generation=" + generation);
                    return;
                }
                result = nativeRun(surface, shaders.toString(), generation);
            } catch (IOException | RuntimeException error) {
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
        });
    }
}
