package com.aicorp.agora

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import androidx.core.app.NotificationCompat
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.net.URLEncoder
import java.util.concurrent.atomic.AtomicInteger

class AgoraPushService : Service() {

    companion object {
        const val CHANNEL_SERVICE = "agora_service"
        const val CHANNEL_ALERTS = "agora_alerts"
        const val NOTIF_SERVICE_ID = 1001
        const val ACTION_REFRESH = "com.aicorp.agora.REFRESH_PUSH"
        private val alertIdGen = AtomicInteger(2000)

        fun startOrRefresh(ctx: Context) {
            if (Prefs.getToken(ctx).isBlank()) return
            val intent = Intent(ctx, AgoraPushService::class.java).setAction(ACTION_REFRESH)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                ctx.startForegroundService(intent)
            } else {
                ctx.startService(intent)
            }
        }

        fun stop(ctx: Context) {
            ctx.stopService(Intent(ctx, AgoraPushService::class.java))
        }
    }

    private lateinit var httpClient: OkHttpClient
    private val mainHandler = Handler(Looper.getMainLooper())
    private var activeWs: WebSocket? = null
    private var currentLinkLabel = "连接中…"
    private var preferIpv6Next = true
    private var retryDelayMs = 3000L
    private var stopped = false

    override fun onCreate() {
        super.onCreate()
        createChannels()
        httpClient = TlsHelper.buildClient(this, connectTimeoutSec = 4)
        startForeground(NOTIF_SERVICE_ID, buildServiceNotification("正在连接 Agora 总部…"))
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        stopped = false
        if (Prefs.getToken(this).isBlank()) {
            stopSelf()
            return START_NOT_STICKY
        }
        mainHandler.removeCallbacksAndMessages(null)
        preferIpv6Next = true
        retryDelayMs = 3000L
        connectNext()
        return START_STICKY
    }

    override fun onDestroy() {
        stopped = true
        mainHandler.removeCallbacksAndMessages(null)
        activeWs?.close(1000, "service destroyed")
        activeWs = null
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun createChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            val svcCh = NotificationChannel(
                CHANNEL_SERVICE,
                "Agora 后台在线状态",
                NotificationManager.IMPORTANCE_MIN
            ).apply {
                description = "保持与 Agora 总部的低耗电实时推送连接"
                setShowBadge(false)
            }
            val alertCh = NotificationChannel(
                CHANNEL_ALERTS,
                "Agora 重要提醒与拍板通知",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "待老板拍板、员工紧急 DM 与系统异常告警"
                enableVibration(true)
            }
            nm.createNotificationChannel(svcCh)
            nm.createNotificationChannel(alertCh)
        }
    }

    private fun buildServiceNotification(statusText: String): Notification {
        val openIntent = Intent(this, MainActivity::class.java)
        val pi = PendingIntent.getActivity(
            this, 0, openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_SERVICE)
            .setSmallIcon(R.drawable.ic_stat_agora)
            .setContentTitle("Agora 总部在线")
            .setContentText(statusText)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(pi)
            .build()
    }

    private fun updateServiceStatus(statusText: String) {
        currentLinkLabel = statusText
        val nm = getSystemService(NotificationManager::class.java)
        nm.notify(NOTIF_SERVICE_ID, buildServiceNotification(statusText))
    }

    private fun connectNext() {
        if (stopped) return
        val token = Prefs.getToken(this)
        if (token.isBlank()) {
            stopSelf()
            return
        }

        activeWs?.cancel()
        activeWs = null

        val ipv6 = Prefs.getIpv6Url(this)
        val tailscale = Prefs.getTailscaleUrl(this)
        val useIpv6 = preferIpv6Next && ipv6.isNotBlank()
        val baseUrl = if (useIpv6) ipv6 else tailscale
        val linkName = if (useIpv6) "⚡ IPv6 直连" else "🌐 Tailscale 兜底"

        val wsBase = baseUrl.replaceFirst("^https://".toRegex(), "wss://")
            .replaceFirst("^http://".toRegex(), "ws://")
        val encodedTok = URLEncoder.encode(token, "UTF-8")
        val wsUrl = "$wsBase/ws?session_token=$encodedTok"

        val req = Request.Builder().url(wsUrl).build()
        activeWs = httpClient.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                retryDelayMs = 3000L
                updateServiceStatus("$linkName · 离线推送就绪")
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                handleEnvelope(webSocket, text)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (code == 4401) {
                    Prefs.clearSession(this@AgoraPushService)
                    stopSelf()
                    return
                }
                scheduleReconnect(useIpv6)
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                if (response?.code == 401) {
                    Prefs.clearSession(this@AgoraPushService)
                    stopSelf()
                    return
                }
                scheduleReconnect(useIpv6)
            }
        })
    }

    private fun scheduleReconnect(failedWasIpv6: Boolean) {
        if (stopped) return
        // If IPv6 just failed, immediately fail over to Tailscale within 600ms; otherwise backoff and try IPv6 again
        val delay = if (failedWasIpv6) {
            preferIpv6Next = false
            600L
        } else {
            preferIpv6Next = true
            val d = retryDelayMs
            retryDelayMs = (retryDelayMs * 2).coerceAtMost(30_000L)
            d
        }
        updateServiceStatus("正在重连…")
        mainHandler.removeCallbacksAndMessages(null)
        mainHandler.postDelayed({ connectNext() }, delay)
    }

    private fun handleEnvelope(ws: WebSocket, raw: String) {
        try {
            val obj = JSONObject(raw)
            when (obj.optString("type")) {
                "ping" -> ws.send("""{"type":"pong"}""")
                "notification.push" -> {
                    val p = obj.optJSONObject("payload") ?: return
                    val title = p.optString("title", "Agora 新提醒")
                    val body = p.optString("body", "")
                    val topicId = if (p.has("topic_id") && !p.isNull("topic_id")) p.optInt("topic_id", -1) else -1
                    showAlert(title, body, topicId)
                }
            }
        } catch (_: Exception) {
            // ignore malformed event
        }
    }

    private fun showAlert(title: String, body: String, topicId: Int) {
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            if (topicId > 0) putExtra(MainActivity.EXTRA_TOPIC_ID, topicId)
        }
        val reqCode = alertIdGen.incrementAndGet()
        val pi = PendingIntent.getActivity(
            this, reqCode, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notif = NotificationCompat.Builder(this, CHANNEL_ALERTS)
            .setSmallIcon(R.drawable.ic_stat_agora)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setDefaults(NotificationCompat.DEFAULT_ALL)
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        val nm = getSystemService(NotificationManager::class.java)
        nm.notify(reqCode, notif)
    }
}
