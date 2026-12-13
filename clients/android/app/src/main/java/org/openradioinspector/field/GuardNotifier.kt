package org.openradioinspector.field

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.SystemClock

/** Android notification policy is independent from acquisition and the full journal. */
internal class GuardNotifier(private val context: Context) {
    private val manager = requireNotNull(context.getSystemService(NotificationManager::class.java))
    private var lastSound: Long? = null

    fun announce(frame: GuardFrame) {
        val hit = frame.hits.firstOrNull { it.kind in listOf("gone", "new", "persistent", "returned") } ?: return
        if (Build.VERSION.SDK_INT >= 33 && context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED) return
        if (!manager.areNotificationsEnabled()) return
        manager.createNotificationChannel(NotificationChannel(CHANNEL, "Охрана спектра", NotificationManager.IMPORTANCE_HIGH))
        val now = SystemClock.elapsedRealtime()
        if (lastSound?.let { now - it < 15_000L } == true) return
        val intent = Intent(context, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        val open = PendingIntent.getActivity(context, 48, intent, PendingIntent.FLAG_IMMUTABLE)
        val text = "${level(hit.dbm)} дБм · ${GuardBands.hint(hit.hz)}"
        val notification = Notification.Builder(context, CHANNEL)
            .setSmallIcon(android.R.drawable.stat_notify_more)
            .setContentTitle("${hit.title} · ${showMHz(hit.hz)} МГц")
            .setContentText(text).setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(open).setAutoCancel(true)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
        manager.notify(ALARM, notification.build())
        lastSound = now
    }

    companion object {
        const val CHANNEL = "field-spectrum-guard"
        private const val ALARM = 48
    }
}
