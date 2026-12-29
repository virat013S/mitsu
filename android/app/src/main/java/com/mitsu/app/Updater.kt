package com.mitsu.app

import android.app.DownloadManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Environment
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/**
 * In-app updates (Ultron-style): check the GitHub release for this
 * repo, download the APK, and hand it to Android's installer.
 * Debug-signed sideload builds update in place over themselves.
 */
object Updater {
    const val REPO = "virat013S/mitsu"
    const val LATEST_URL = "https://api.github.com/repos/$REPO/releases/latest"

    data class ReleaseInfo(val tag: String, val url: String, val name: String)

    fun currentVersion(): String =
        try {
            BuildConfig.VERSION_NAME
        } catch (_: Throwable) {
            "0.0"
        }

    fun isNewer(remote: String, local: String): Boolean {
        fun parts(v: String) = v.trim().trimStart('v').split(".")
            .map { it.filter { c -> c.isDigit() }.toIntOrNull() ?: 0 }
        val r = parts(remote)
        val l = parts(local)
        for (i in 0 until maxOf(r.size, l.size)) {
            val rv = r.getOrElse(i) { 0 }
            val lv = l.getOrElse(i) { 0 }
            if (rv != lv) return rv > lv
        }
        return false
    }

    fun fetchLatest(): ReleaseInfo? {
        val conn = (URL(LATEST_URL).openConnection() as HttpURLConnection).apply {
            connectTimeout = 15_000
            readTimeout = 30_000
            setRequestProperty("Accept", "application/vnd.github+json")
            setRequestProperty("User-Agent", "MitsuAndroid")
        }
        val code = conn.responseCode
        if (code !in 200..299) {
            conn.disconnect()
            return null
        }
        val text = conn.inputStream.bufferedReader().use { it.readText() }
        conn.disconnect()
        val obj = JSONObject(text)
        val assets = obj.optJSONArray("assets") ?: return null
        for (i in 0 until assets.length()) {
            val a = assets.optJSONObject(i) ?: continue
            val name = a.optString("name")
            if (name.endsWith(".apk")) {
                return ReleaseInfo(
                    tag = obj.optString("tag_name"),
                    url = a.optString("browser_download_url"),
                    name = name)
            }
        }
        return null
    }

    fun downloadAndInstall(ctx: Context, info: ReleaseInfo): Boolean {
        return try {
            val req = DownloadManager.Request(Uri.parse(info.url)).apply {
                setTitle("Mitsu ${info.tag}")
                setDescription("Updating Mitsu…")
                setDestinationInExternalPublicDir(
                    Environment.DIRECTORY_DOWNLOADS, info.name)
            }
            val dm = ctx.getSystemService(DownloadManager::class.java)
            val id = dm?.enqueue(req) ?: return false
            // Poll briefly, then open the installer when it lands.
            Thread {
                val deadline = System.currentTimeMillis() + 10 * 60_000
                while (System.currentTimeMillis() < deadline) {
                    val q = DownloadManager.Query().setFilterById(id)
                    val cursor = dm.query(q)
                    var done = false
                    cursor?.use {
                        if (it.moveToFirst()) {
                            val status = it.getInt(
                                it.getColumnIndexOrThrow(
                                    DownloadManager.COLUMN_STATUS))
                            done = status == DownloadManager.STATUS_SUCCESSFUL
                        }
                    }
                    if (done) {
                        val apk = File(
                            Environment.getExternalStoragePublicDirectory(
                                Environment.DIRECTORY_DOWNLOADS), info.name)
                        if (apk.exists()) installApk(ctx, apk)
                        return@Thread
                    }
                    try { Thread.sleep(1500) } catch (_: Exception) { return@Thread }
                }
            }.start()
            true
        } catch (_: Exception) {
            false
        }
    }

    private fun installApk(ctx: Context, apk: File) {
        val uri = try {
            FileProvider.getUriForFile(ctx, "${ctx.packageName}.fileprovider", apk)
        } catch (_: Exception) {
            Uri.fromFile(apk)
        }
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        try {
            ctx.startActivity(intent)
        } catch (_: Exception) {
        }
    }
}
