package com.aicorp.agora

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.net.http.SslError
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.SslErrorHandler
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import okhttp3.Request
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

class MainActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_TOPIC_ID = "agora_topic_id"
    }

    private lateinit var webView: WebView
    private lateinit var overlayView: LinearLayout
    private lateinit var statusText: TextView
    private lateinit var detailText: TextView
    private lateinit var spinner: ProgressBar
    private lateinit var actionRow: LinearLayout

    private val mainHandler = Handler(Looper.getMainLooper())
    private val probeExecutor = Executors.newCachedThreadPool()
    private var fileUploadCallback: ValueCallback<Array<Uri>>? = null
    private var activeBaseUrl: String = ""
    private var pageMounted = false
    private var pendingTopicId: Int = -1
    private var watchdogToken = 0

    private val filePickerLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val uris = WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data)
        fileUploadCallback?.onReceiveValue(uris)
        fileUploadCallback = null
    }

    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { _ ->
        if (Prefs.getToken(this).isNotBlank()) {
            AgoraPushService.startOrRefresh(this)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        window.statusBarColor = Color.parseColor("#0c0f14")
        window.navigationBarColor = Color.parseColor("#0c0f14")

        pendingTopicId = intent?.getIntExtra(EXTRA_TOPIC_ID, -1) ?: -1

        val root = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#0c0f14"))
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        webView = WebView(this).apply {
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
            setBackgroundColor(Color.parseColor("#0c0f14"))
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.allowFileAccess = false
            settings.cacheMode = WebSettings.LOAD_DEFAULT
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            settings.userAgentString = settings.userAgentString + " AgoraAndroid/1.0.4"
        }

        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setAcceptThirdPartyCookies(webView, true)

        webView.addJavascriptInterface(NativeBridge(), "AgoraNative")

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url.toString()
                val host = request.url.host ?: ""
                val isAgora = host.endsWith("example.ts.net") ||
                    url.startsWith(Prefs.getIpv6Url(this@MainActivity)) ||
                    url.startsWith(Prefs.getTailscaleUrl(this@MainActivity))
                if (isAgora) return false
                try {
                    startActivity(Intent(Intent.ACTION_VIEW, request.url))
                } catch (_: Exception) {
                }
                return true
            }

            override fun onReceivedSslError(
                view: WebView,
                handler: SslErrorHandler,
                error: SslError
            ) {
                if (TlsHelper.isSignedByAgoraCa(this@MainActivity, error.certificate)) {
                    handler.proceed()
                } else {
                    handler.cancel()
                    showOverlayError(
                        "TLS 证书校验未通过",
                        "URL: ${error.url}\n请尝试切换备用链路。"
                    )
                }
            }

            override fun onPageFinished(view: WebView, url: String) {
                // Verify React actually mounted (not blank / truncated JS)
                mainHandler.postDelayed({
                    if (isFinishing || isDestroyed) return@postDelayed
                    view.evaluateJavascript(
                        "(function(){var r=document.getElementById('root');return r && r.innerText && r.innerText.trim().length > 0 && !document.getElementById('boot-msg') ? 'MOUNTED' : (document.getElementById('boot-msg') ? document.getElementById('boot-msg').innerText : 'EMPTY');})()"
                    ) { res ->
                        if (res != null && res.contains("MOUNTED")) {
                            pageMounted = true
                            hideOverlay()
                        }
                    }
                }, 400)
            }

            override fun onReceivedError(
                view: WebView,
                request: WebResourceRequest,
                error: WebResourceError
            ) {
                if (request.isForMainFrame) {
                    tryAlternateOrShowError("连接失败 (${error.errorCode}: ${error.description})")
                }
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
                if (!pageMounted && newProgress in 1..99) {
                    statusText.text = "正在加载 Agora ($newProgress%)…"
                }
                if (newProgress >= 100 && !pageMounted) {
                    // Recheck mount right after 100%
                    mainHandler.postDelayed({
                        webView.evaluateJavascript(
                            "(function(){var r=document.getElementById('root');return (r && !document.getElementById('boot-msg') && r.innerText.trim().length > 0) ? 'MOUNTED' : 'WAIT';})()"
                        ) { res ->
                            if (res != null && res.contains("MOUNTED")) {
                                pageMounted = true
                                hideOverlay()
                            }
                        }
                    }, 350)
                }
            }

            override fun onConsoleMessage(cm: ConsoleMessage?): Boolean {
                if (cm?.messageLevel() == ConsoleMessage.MessageLevel.ERROR && !pageMounted) {
                    detailText.text = "JS: ${cm.message()}"
                }
                return super.onConsoleMessage(cm)
            }

            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?
            ): Boolean {
                fileUploadCallback?.onReceiveValue(null)
                fileUploadCallback = filePathCallback
                return try {
                    val intent = fileChooserParams?.createIntent() ?: Intent(Intent.ACTION_GET_CONTENT).apply {
                        type = "*/*"
                        addCategory(Intent.CATEGORY_OPENABLE)
                    }
                    filePickerLauncher.launch(intent)
                    true
                } catch (_: Exception) {
                    fileUploadCallback = null
                    false
                }
            }
        }

        webView.setDownloadListener { url, _, _, _, _ ->
            try {
                startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
            } catch (_: Exception) {
            }
        }

        overlayView = buildSplashOverlay()
        root.addView(webView)
        root.addView(overlayView)
        setContentView(root)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (pageMounted) {
                    webView.evaluateJavascript(
                        "(function(){try{return window.__agoraHandleBack ? !!window.__agoraHandleBack() : false;}catch(e){return false;}})()"
                    ) { res ->
                        if (res != "true") {
                            moveTaskToBack(true)
                        }
                    }
                } else {
                    moveTaskToBack(true)
                }
            }
        })

        requestNotifPermissionIfNeeded()
        probeAndLoad(preferIpv6 = true)

        if (Prefs.getToken(this).isNotBlank()) {
            AgoraPushService.startOrRefresh(this)
        }
    }

    private fun buildSplashOverlay(): LinearLayout {
        val dp = resources.displayMetrics.density
        val pad = (28 * dp).toInt()

        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#0c0f14"))
            setPadding(pad, pad, pad, pad)
            layoutParams = FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT
            )
        }

        val icon = ImageView(this).apply {
            setImageResource(R.drawable.ic_launcher_foreground)
            layoutParams = LinearLayout.LayoutParams((84 * dp).toInt(), (84 * dp).toInt())
        }
        val title = TextView(this).apply {
            text = "Agora"
            textSize = 22f
            setTypeface(null, Typeface.BOLD)
            setTextColor(Color.WHITE)
            gravity = Gravity.CENTER
        }
        spinner = ProgressBar(this).apply {
            isIndeterminate = true
            layoutParams = LinearLayout.LayoutParams((32 * dp).toInt(), (32 * dp).toInt()).apply {
                topMargin = (18 * dp).toInt()
                bottomMargin = (12 * dp).toInt()
            }
        }
        statusText = TextView(this).apply {
            text = "正在优选公网 IPv6 直连…"
            textSize = 14f
            setTextColor(Color.parseColor("#e2e8f0"))
            gravity = Gravity.CENTER
        }
        detailText = TextView(this).apply {
            text = ""
            textSize = 12f
            setTextColor(Color.parseColor("#94a3b8"))
            gravity = Gravity.CENTER
            setPadding(0, (8 * dp).toInt(), 0, (16 * dp).toInt())
        }
        actionRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            visibility = View.GONE
        }

        fun makeBtn(label: String, bgHex: String, onClick: () -> Unit): Button {
            return Button(this).apply {
                text = label
                textSize = 12f
                isAllCaps = false
                setTextColor(Color.WHITE)
                setBackgroundColor(Color.parseColor(bgHex))
                setPadding((14 * dp).toInt(), (8 * dp).toInt(), (14 * dp).toInt(), (8 * dp).toInt())
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                ).apply {
                    marginStart = (6 * dp).toInt()
                    marginEnd = (6 * dp).toInt()
                }
                setOnClickListener { onClick() }
            }
        }

        actionRow.addView(makeBtn("智能重试", "#6366f1") { probeAndLoad(preferIpv6 = true) })
        actionRow.addView(makeBtn("走 IPv6", "#10b981") { loadDirect(Prefs.getIpv6Url(this), "⚡ 公网 IPv6 直连") })
        actionRow.addView(makeBtn("走 Tailscale", "#0ea5e9") { loadDirect(Prefs.getTailscaleUrl(this), "🌐 Tailscale 链路") })

        box.addView(icon)
        box.addView(title)
        box.addView(spinner)
        box.addView(statusText)
        box.addView(detailText)
        box.addView(actionRow)
        return box
    }

    private fun showLoading(title: String, detail: String = "") {
        mainHandler.post {
            overlayView.visibility = View.VISIBLE
            spinner.visibility = View.VISIBLE
            actionRow.visibility = View.GONE
            statusText.text = title
            detailText.text = detail
        }
    }

    private fun showOverlayError(title: String, detail: String) {
        mainHandler.post {
            overlayView.visibility = View.VISIBLE
            spinner.visibility = View.GONE
            actionRow.visibility = View.VISIBLE
            statusText.text = title
            detailText.text = detail
        }
    }

    private fun hideOverlay() {
        mainHandler.post {
            overlayView.visibility = View.GONE
        }
    }

    private fun probeHealth(baseUrl: String, timeoutSec: Long): Pair<Boolean, Long> {
        if (baseUrl.isBlank()) return Pair(false, -1)
        val t0 = System.currentTimeMillis()
        return try {
            val client = TlsHelper.buildClient(this, connectTimeoutSec = timeoutSec, callTimeoutSec = timeoutSec)
            val req = Request.Builder().url("${baseUrl.trimEnd('/')}/api/health").get().build()
            client.newCall(req).execute().use { resp ->
                Pair(resp.isSuccessful, (System.currentTimeMillis() - t0).coerceAtLeast(1))
            }
        } catch (_: Exception) {
            Pair(false, -1)
        }
    }

    private fun probeAndLoad(preferIpv6: Boolean) {
        pageMounted = false
        val ipv6 = Prefs.getIpv6Url(this)
        val ts = Prefs.getTailscaleUrl(this)
        showLoading("正在连接 Agora（并行竞速 IPv6 / Tailscale）…", ts)

        probeExecutor.execute {
            val winner = AtomicReference<Pair<String, String>?>(null)
            val tsReady = AtomicReference<Long?>(null)
            val ipv6Done = AtomicBoolean(false)
            val latch = CountDownLatch(2)

            if (preferIpv6 && ipv6.isNotBlank()) {
                probeExecutor.execute {
                    val (ok6, rtt6) = probeHealth(ipv6, 2)
                    ipv6Done.set(true)
                    if (ok6 && winner.compareAndSet(null, Pair(ipv6, "⚡ 公网 IPv6 直连 (${rtt6}ms)"))) {
                        mainHandler.post { loadDirect(ipv6, "⚡ 公网 IPv6 直连 (${rtt6}ms)") }
                    }
                    latch.countDown()
                }
            } else {
                ipv6Done.set(true)
                latch.countDown()
            }

            probeExecutor.execute {
                val (okTs, rttTs) = probeHealth(ts, 5)
                if (okTs) {
                    tsReady.set(rttTs)
                    // Give IPv6 at most 250ms head start; if IPv6 isn't immediately ready, open Tailscale right away!
                    if (!ipv6Done.get()) {
                        try { Thread.sleep(250) } catch (_: InterruptedException) {}
                    }
                    if (winner.compareAndSet(null, Pair(ts, "🌐 Tailscale 链路 (${rttTs}ms)"))) {
                        mainHandler.post { loadDirect(ts, "🌐 Tailscale 链路 (${rttTs}ms)") }
                    }
                }
                latch.countDown()
            }

            latch.await(6, TimeUnit.SECONDS)
            if (winner.get() == null) {
                val rttTs = tsReady.get()
                if (rttTs != null) {
                    mainHandler.post { loadDirect(ts, "🌐 Tailscale 链路 (${rttTs}ms)") }
                } else {
                    showOverlayError(
                        "双链路暂时无法连通",
                        "IPv6 ($ipv6) 与 Tailscale ($ts) 均未响应，请检查手机网络后点击重试。"
                    )
                }
            }
        }
    }

    private fun loadDirect(baseUrl: String, label: String) {
        pageMounted = false
        activeBaseUrl = baseUrl.trimEnd('/')
        val fullUrl = if (pendingTopicId > 0) "$activeBaseUrl/#/topic/$pendingTopicId" else "$activeBaseUrl/"
        showLoading("已连接 $label，正在打开界面…", activeBaseUrl)
        webView.stopLoading()
        webView.loadUrl(fullUrl)

        // Watchdog: if React hasn't mounted within 12s (e.g. stalled JS over slow relay), auto-failover or reveal controls
        val myToken = ++watchdogToken
        mainHandler.postDelayed({
            if (isFinishing || isDestroyed || myToken != watchdogToken || pageMounted) return@postDelayed
            tryAlternateOrShowError("页面加载超时（12秒未渲染完成）")
        }, 12_000)
    }

    private fun tryAlternateOrShowError(reason: String) {
        val ipv6 = Prefs.getIpv6Url(this).trimEnd('/')
        val ts = Prefs.getTailscaleUrl(this).trimEnd('/')
        if (activeBaseUrl == ts && ipv6.isNotBlank()) {
            probeExecutor.execute {
                val (ok6, rtt6) = probeHealth(ipv6, 2)
                if (ok6) {
                    mainHandler.post { loadDirect(ipv6, "⚡ 自动切公网 IPv6 (${rtt6}ms)") }
                } else {
                    showOverlayError("加载未完成", "$reason\n当前链路：$activeBaseUrl")
                }
            }
        } else {
            showOverlayError("加载未完成", "$reason\n当前链路：$activeBaseUrl")
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        val tid = intent.getIntExtra(EXTRA_TOPIC_ID, -1)
        if (tid > 0) {
            pendingTopicId = tid
            webView.post {
                webView.evaluateJavascript("window.location.hash = '#/topic/$tid';", null)
            }
        }
    }

    override fun onDestroy() {
        mainHandler.removeCallbacksAndMessages(null)
        probeExecutor.shutdownNow()
        super.onDestroy()
    }

    private fun requestNotifPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this, Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    inner class NativeBridge {
        @JavascriptInterface
        fun syncSession(token: String, ipv6Url: String?, tailscaleUrl: String?) {
            Prefs.saveSession(this@MainActivity, token, ipv6Url, tailscaleUrl)
            AgoraPushService.startOrRefresh(this@MainActivity)
        }

        @JavascriptInterface
        fun clearSession() {
            Prefs.clearSession(this@MainActivity)
            AgoraPushService.stop(this@MainActivity)
        }

        @JavascriptInterface
        fun getAppVersion(): String = "1.0.4"

        @JavascriptInterface
        fun installApk(downloadUrl: String, sessionToken: String?) {
            mainHandler.post {
                Toast.makeText(this@MainActivity, "正在下载最新版 Agora 安装包…", Toast.LENGTH_SHORT).show()
            }
            probeExecutor.execute {
                try {
                    val tok = if (!sessionToken.isNullOrBlank()) sessionToken else Prefs.getToken(this@MainActivity)
                    val client = TlsHelper.buildClient(this@MainActivity, connectTimeoutSec = 10, callTimeoutSec = 90)
                    val reqBuilder = Request.Builder().url(downloadUrl)
                    if (tok.isNotBlank()) {
                        reqBuilder.header("Authorization", "Bearer $tok")
                    }
                    val outDir = File(cacheDir, "updates").apply { mkdirs() }
                    val outFile = File(outDir, "Agora-update.apk")
                    client.newCall(reqBuilder.build()).execute().use { resp ->
                        if (!resp.isSuccessful) throw RuntimeException("HTTP ${resp.code}")
                        val body = resp.body ?: throw RuntimeException("Empty APK body")
                        outFile.outputStream().use { fos -> body.byteStream().copyTo(fos) }
                    }
                    val contentUri = FileProvider.getUriForFile(
                        this@MainActivity,
                        "${packageName}.fileprovider",
                        outFile
                    )
                    mainHandler.post {
                        val installIntent = Intent(Intent.ACTION_VIEW).apply {
                            setDataAndType(contentUri, "application/vnd.android.package-archive")
                            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        }
                        startActivity(installIntent)
                    }
                } catch (e: Exception) {
                    mainHandler.post {
                        Toast.makeText(this@MainActivity, "更新下载失败: ${e.message}", Toast.LENGTH_LONG).show()
                    }
                }
            }
        }
    }
}
