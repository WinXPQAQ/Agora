package com.aicorp.agora

import android.content.Context
import android.net.http.SslCertificate
import android.os.Build
import okhttp3.OkHttpClient
import java.io.ByteArrayInputStream
import java.security.KeyStore
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509TrustManager

object TlsHelper {
    private fun loadAgoraCa(ctx: Context): X509Certificate {
        val cf = CertificateFactory.getInstance("X.509")
        return ctx.resources.openRawResource(R.raw.agora_root_ca).use {
            cf.generateCertificate(it) as X509Certificate
        }
    }

    /**
     * Cryptographically verify whether a WebView SslCertificate was issued by our bundled Agora Root CA.
     * Never blindly trusts arbitrary self-signed certs.
     */
    fun isSignedByAgoraCa(ctx: Context, sslCert: SslCertificate?): Boolean {
        if (sslCert == null) return false
        return try {
            val ca = loadAgoraCa(ctx)
            val x509: X509Certificate? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                sslCert.x509Certificate
            } else {
                val bundle = SslCertificate.saveState(sslCert)
                val bytes = bundle.getByteArray("x509-certificate")
                if (bytes != null) {
                    CertificateFactory.getInstance("X.509")
                        .generateCertificate(ByteArrayInputStream(bytes)) as? X509Certificate
                } else null
            }
            if (x509 == null) return false
            x509.checkValidity()
            x509.verify(ca.publicKey)
            true
        } catch (_: Exception) {
            false
        }
    }

    fun buildClient(ctx: Context, connectTimeoutSec: Long = 5, callTimeoutSec: Long = 0): OkHttpClient {
        val agoraCert = loadAgoraCa(ctx)

        val sysTmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
        sysTmf.init(null as KeyStore?)
        val sysTm = sysTmf.trustManagers.filterIsInstance<X509TrustManager>().first()

        val customKs = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
            load(null, null)
            setCertificateEntry("agora_root_ca", agoraCert)
        }
        val customTmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
        customTmf.init(customKs)
        val customTm = customTmf.trustManagers.filterIsInstance<X509TrustManager>().first()

        val combinedTm = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                sysTm.checkClientTrusted(chain, authType)
            }

            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                try {
                    sysTm.checkServerTrusted(chain, authType)
                } catch (_: Exception) {
                    customTm.checkServerTrusted(chain, authType)
                }
            }

            override fun getAcceptedIssuers(): Array<X509Certificate> {
                return sysTm.acceptedIssuers + customTm.acceptedIssuers
            }
        }

        val sslCtx = SSLContext.getInstance("TLS").apply {
            init(null, arrayOf(combinedTm), null)
        }

        val builder = OkHttpClient.Builder()
            .sslSocketFactory(sslCtx.socketFactory, combinedTm)
            .connectTimeout(connectTimeoutSec, TimeUnit.SECONDS)
            .readTimeout(if (callTimeoutSec > 0) callTimeoutSec else 0, TimeUnit.SECONDS)
            .pingInterval(30, TimeUnit.SECONDS)

        if (callTimeoutSec > 0) {
            builder.callTimeout(callTimeoutSec, TimeUnit.SECONDS)
        }
        return builder.build()
    }
}
