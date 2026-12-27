package bd.com.athome.attendence.twa;

import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;
import android.os.Build;

/** The three kinds of notifications a person can silence one by one. The server names them too: apps/notifications/app_push.py. */
final class Channels {
    static final String ANNOUNCEMENTS = "announcements";
    static final String TASKS = "tasks";
    static final String ATTENDANCE = "attendance";

    private Channels() {
    }

    static void create(Context context) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) {
            return;
        }
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        manager.deleteNotificationChannel("signtech_alerts"); // the only one up to 2.0.0
        add(context, manager, ANNOUNCEMENTS, R.string.channel_announcements, R.string.channel_announcements_text);
        add(context, manager, TASKS, R.string.channel_tasks, R.string.channel_tasks_text);
        add(context, manager, ATTENDANCE, R.string.channel_attendance, R.string.channel_attendance_text);
    }

    @androidx.annotation.RequiresApi(Build.VERSION_CODES.O)
    private static void add(Context context, NotificationManager manager, String id, int name, int text) {
        NotificationChannel channel = new NotificationChannel(id, context.getString(name), NotificationManager.IMPORTANCE_HIGH);
        channel.setDescription(context.getString(text));
        manager.createNotificationChannel(channel);
    }

    static String forType(String type) {
        if ("announcement".equals(type) || "notice".equals(type)) {
            return ANNOUNCEMENTS;
        }
        return "missing".equals(type) || "late".equals(type) ? ATTENDANCE : TASKS;
    }
}
