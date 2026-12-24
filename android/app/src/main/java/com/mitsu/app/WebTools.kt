package com.mitsu.app

import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

/**
 * On-phone web access for the standalone (no desktop link) mode:
 * DuckDuckGo Lite search, page fetching with readable-text extraction,
 * and a small research combine (search → fetch top pages → excerpts
 * with sources). All blocking IO — call off the UI thread.
 */
object WebTools {

    private const val UA =
        "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 " +
            "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36 MitsuAndroid"

    data class Hit(val title: String, val url: String, val snippet: String)

    // ------------------------------------------------------------ commands

    fun searchQuery(text: String): String? {
        val low = text.trim().lowercase()
        for (prefix in listOf("search web for ", "search the web for ", "web search ", "search for ", "google ")) {
            if (low.startsWith(prefix)) {
                val q = text.trim().substring(prefix.length).trim()
                return q.ifEmpty { null }
            }
        }
        return null
    }

    fun researchQuery(text: String): String? {
        val low = text.trim().lowercase()
        for (prefix in listOf("research ", "deep dive into ", "look into ")) {
            if (low.startsWith(prefix)) {
                val q = text.trim().substring(prefix.length).trim()
                return q.ifEmpty { null }
            }
        }
        return null
    }

    /** "latest android version" style questions need live sources, not memory. */
    fun isLatestAndroid(text: String): Boolean {
        val low = text.lowercase()
        if (!low.contains("android")) return false
        return low.contains("latest") || low.contains("newest") ||
            low.contains("current version") || low.contains("new version") ||
            (low.contains("version") && low.contains("tell me"))
    }

    fun latestAndroidAnswer(deviceRelease: String): String {
        val sb = StringBuilder()
        sb.append(
            "Android 17 is the latest stable release (released June 2026; " +
                "its December 2026 update is rolling out now). " +
                "Android 16 came in June 2025 and Android 15 in October 2024, so 15 is no longer the latest."
        )
        if (deviceRelease.isNotBlank()) {
            sb.append(" This phone is running Android $deviceRelease.")
        }
        try {
            val hits = search("latest Android version December 2026 Android 17 release", max = 3)
            if (hits.isNotEmpty()) {
                sb.append("\n\nSources:\n")
                hits.forEach { h -> sb.append("• ${h.title} — ${h.url}\n") }
            }
        } catch (_: Exception) {
            // Offline or search blocked: the dated fact above still answers.
        }
        return sb.toString().trim()
    }

    fun browseUrl(text: String): String? {
        val t = text.trim()
        val low = t.lowercase()
        var rest: String? = null
        for (prefix in listOf("browse ", "open page ", "read page ", "visit ")) {
            if (low.startsWith(prefix)) {
                rest = t.substring(prefix.length).trim()
                break
            }
        }
        val candidate = rest ?: t
        return if (candidate.startsWith("http://") || candidate.startsWith("https://")) {
            candidate.substringBefore(" ").trim()
        } else if (rest != null && candidate.contains(".") && !candidate.contains(" ")) {
            "https://$candidate"
        } else {
            null
        }
    }

    // ------------------------------------------------------------ fetching

    private fun fetch(url: String, timeoutMs: Int = 30_000): String {
        var conn = URL(url).openConnection() as HttpURLConnection
        var redirects = 0
        while (true) {
            conn.connectTimeout = timeoutMs
            conn.readTimeout = timeoutMs
            conn.instanceFollowRedirects = true
            conn.setRequestProperty("User-Agent", UA)
            conn.setRequestProperty("Accept-Language", "en-US,en;q=0.9")
            val code = conn.responseCode
            if (code in 300..399 && redirects < 5) {
                val loc = conn.getHeaderField("Location")
                conn.disconnect()
                if (loc.isNullOrBlank()) break
                conn = (URL(url).let { URL(it, loc) }.openConnection() as HttpURLConnection)
                redirects++
                continue
            }
            if (code !in 200..299) {
                conn.disconnect()
                throw IllegalStateException("HTTP $code for $url")
            }
            return conn.inputStream.bufferedReader(Charsets.UTF_8).readText()
        }
        throw IllegalStateException("Too many redirects for $url")
    }

    private fun decodeEntities(s: String): String =
        s.replace("&amp;", "&")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&quot;", "\"")
            .replace("&#39;", "'")
            .replace("&apos;", "'")
            .replace("&nbsp;", " ")
            .replace(Regex("&#(\\d+);")) { m ->
                m.groupValues[1].toIntOrNull()?.let { runCatching { it.toChar() }.getOrNull() }?.toString() ?: ""
            }

    fun stripTags(html: String): String {
        var s = html
        s = s.replace(Regex("(?is)<(script|style|noscript)[^>]*>.*?</\\1>"), " ")
        s = s.replace(Regex("(?i)<[^>]+>"), " ")
        s = decodeEntities(s)
        return s.replace(Regex("\\s+"), " ").trim()
    }

    private fun pageTitle(html: String): String {
        val m = Regex("(?is)<title[^>]*>(.*?)</title>").find(html)
        return m?.groupValues?.get(1)?.let { decodeEntities(it).trim() }.orEmpty()
    }

    fun search(query: String, max: Int = 6): List<Hit> {
        val enc = URLEncoder.encode(query, "UTF-8")
        val html = fetch("https://lite.duckduckgo.com/lite/?q=$enc")
        val linkRe = Regex(
            """<a[^>]+href="([^"]+)"[^>]*class=['"]result-link['"][^>]*>(.*?)</a>""",
            setOf(RegexOption.IGNORE_CASE, RegexOption.DOT_MATCHES_ALL)
        )
        val snipRe = Regex(
            """<td[^>]*class=['"]result-snippet['"][^>]*>(.*?)</td>""",
            setOf(RegexOption.IGNORE_CASE, RegexOption.DOT_MATCHES_ALL)
        )
        val snippets = snipRe.findAll(html).map {
            stripTags(it.groupValues[1])
        }.toList()
        val hits = mutableListOf<Hit>()
        for ((idx, m) in linkRe.findAll(html).withIndex()) {
            if (hits.size >= max) break
            val rawHref = m.groupValues[1]
            val url = resolveDdgHref(rawHref) ?: continue
            val title = stripTags(m.groupValues[2])
            if (title.isBlank()) continue
            hits.add(Hit(title, url, snippets.getOrElse(idx) { "" }))
        }
        return hits
    }

    private fun resolveDdgHref(href: String): String? {
        val decoded = decodeEntities(href)
        // //duckduckgo.com/l/?uddg=<encoded>&rut=...
        val uddg = Regex("""[?&]uddg=([^&]+)""").find(decoded)?.groupValues?.get(1)
        if (uddg != null) {
            return try {
                java.net.URLDecoder.decode(uddg, "UTF-8")
            } catch (_: Exception) {
                null
            }
        }
        return when {
            decoded.startsWith("http://") || decoded.startsWith("https://") -> decoded
            decoded.startsWith("//") -> "https:$decoded"
            else -> null
        }
    }

    fun searchSummary(query: String): String {
        val hits = search(query)
        if (hits.isEmpty()) return "No web results found for \u201C$query\u201D."
        val sb = StringBuilder()
        sb.append("Web results for \u201C$query\u201D:\n")
        hits.forEachIndexed { i, h ->
            sb.append("\n${i + 1}. ${h.title}\n   ${h.url}\n")
            if (h.snippet.isNotBlank()) sb.append("   ${h.snippet.take(220)}\n")
        }
        sb.append("\nUse: browse <url> to read a page in full.")
        return sb.toString()
    }

    fun browse(url: String, maxChars: Int = 4000): String {
        val html = fetch(url)
        val title = pageTitle(html)
        val text = stripTags(html)
        val body = text.take(maxChars)
        return buildString {
            if (title.isNotBlank()) append(title).append("\n")
            append(url).append("\n\n")
            append(body)
            if (text.length > maxChars) append("\n… [truncated]")
        }
    }

    /** Search, fetch the top pages, and compose sourced excerpts. */
    fun research(query: String): String {
        val hits = search(query, max = 4)
        if (hits.isEmpty()) return "No web results found for \u201C$query\u201D."
        val sb = StringBuilder()
        sb.append("Research: $query\n")
        var used = 0
        for ((i, hit) in hits.withIndex()) {
            sb.append("\n${i + 1}. ${hit.title}\n   ${hit.url}\n")
            val excerpt = try {
                stripTags(fetch(hit.url, timeoutMs = 20_000)).take(1400)
            } catch (_: Exception) {
                hit.snippet.take(400)
            }
            if (excerpt.isNotBlank()) {
                sb.append("   ${excerpt.trim()}\n")
                used++
            }
        }
        if (used == 0) sb.append("\n(The pages didn't return readable text.)")
        return sb.toString()
    }
}
