package bd.com.athome.attendence.twa;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;

import androidx.core.content.FileProvider;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;

/**
 * Writes files that a page made itself, piece by piece, into Downloads. Before Android 10 that folder needs one more permission;
 * there the file goes into the folder of the app and is opened from the message about it.
 */
final class FileSaver {
    static final class Saved {
        final String name, type;
        final Uri uri;

        Saved(String name, String type, Uri uri) {
            this.name = name;
            this.type = type;
            this.uri = uri;
        }
    }

    private static final class Open {
        Saved file;
        File path;
        OutputStream out;
    }

    private final Context context;
    private final Map<String, Open> files = new HashMap<>();

    FileSaver(Context context) {
        this.context = context;
    }

    /** The number of the new file, or an empty text when it cannot be written. */
    synchronized String start(String wantedName, String wantedType) {
        String name = cleanName(wantedName), type = cleanType(wantedType);
        Open open = new Open();
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                ContentValues values = new ContentValues();
                values.put(MediaStore.MediaColumns.DISPLAY_NAME, name);
                values.put(MediaStore.MediaColumns.MIME_TYPE, type);
                values.put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS);
                values.put(MediaStore.MediaColumns.IS_PENDING, 1);
                Uri uri = resolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
                if (uri == null) {
                    return "";
                }
                open.file = new Saved(name, type, uri);
                open.out = resolver().openOutputStream(uri);
            } else {
                open.path = new File(context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS), System.currentTimeMillis() + "-" + name);
                open.out = new FileOutputStream(open.path);
                open.file = new Saved(name, type, FileProvider.getUriForFile(context, context.getPackageName() + ".fileprovider", open.path));
            }
        } catch (IOException | RuntimeException e) {
            discard(open);
            return "";
        }
        String id = UUID.randomUUID().toString();
        files.put(id, open);
        return id;
    }

    synchronized boolean write(String id, String base64) {
        Open open = files.get(id);
        if (open == null) {
            return false;
        }
        try {
            open.out.write(Base64.decode(base64, Base64.DEFAULT));
            return true;
        } catch (IOException | RuntimeException e) {
            return false;
        }
    }

    /** The finished file, or null. A file that is not complete is removed. */
    synchronized Saved end(String id, boolean complete) {
        Open open = files.remove(id);
        if (open == null) {
            return null;
        }
        try {
            open.out.close();
            if (complete) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.MediaColumns.IS_PENDING, 0);
                    resolver().update(open.file.uri, values, null, null);
                }
                return open.file;
            }
        } catch (IOException | RuntimeException e) {
            // removed below
        }
        discard(open);
        return null;
    }

    private void discard(Open open) {
        if (open.path != null) {
            open.path.delete();
        } else if (open.file != null) {
            resolver().delete(open.file.uri, null, null);
        }
    }

    private ContentResolver resolver() {
        return context.getContentResolver();
    }

    static String cleanName(String wanted) {
        String name = wanted == null ? "" : wanted.replaceAll("[\\\\/:*?\"<>|\\p{Cntrl}]", "_").trim();
        while (name.startsWith(".")) {
            name = name.substring(1);
        }
        if (name.length() > 120) { // keep the ending
            name = name.substring(0, 60) + name.substring(name.length() - 60);
        }
        return name.isEmpty() ? "download" : name;
    }

    static String cleanType(String wanted) {
        String type = wanted == null ? "" : wanted.split(";")[0].trim();
        return type.matches("[\\w.+-]+/[\\w.+-]+") ? type : "application/octet-stream";
    }
}
