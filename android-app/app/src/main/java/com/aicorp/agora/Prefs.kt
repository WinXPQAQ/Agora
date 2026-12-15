package com.aicorp.agora

import android.content.Context

object Prefs {
    private const val NAME = "agora_native_prefs"
    private const val KEY_TOKEN = "session_token"
    private const val KEY_IPV6 = "ipv6_url"
    private const val KEY_TAILSCALE = "tailscale_url"

    const val DEFAULT_TAILSCALE_URL = "https://agora.example.com:8443"
    const val DEFAULT_IPV6_URL = "https://[2409:8a1e:2330:e4e0:365a:60ff:fe72:422f]:8444"

    private fun sp(ctx: Context) = ctx.getSharedPreferences(NAME, Context.MODE_PRIVATE)

    fun saveSession(ctx: Context, token: String, ipv6Url: String?, tailscaleUrl: String?) {
        sp(ctx).edit().apply {
            putString(KEY_TOKEN, token.trim())
            if (!ipv6Url.isNullOrBlank()) putString(KEY_IPV6, ipv6Url.trim().trimEnd('/'))
            if (!tailscaleUrl.isNullOrBlank()) putString(KEY_TAILSCALE, tailscaleUrl.trim().trimEnd('/'))
            apply()
        }
    }

    fun clearSession(ctx: Context) {
        sp(ctx).edit().remove(KEY_TOKEN).apply()
    }

    fun getToken(ctx: Context): String = sp(ctx).getString(KEY_TOKEN, "") ?: ""
    fun getIpv6Url(ctx: Context): String = sp(ctx).getString(KEY_IPV6, DEFAULT_IPV6_URL) ?: DEFAULT_IPV6_URL
    fun getTailscaleUrl(ctx: Context): String = sp(ctx).getString(KEY_TAILSCALE, DEFAULT_TAILSCALE_URL) ?: DEFAULT_TAILSCALE_URL
}
