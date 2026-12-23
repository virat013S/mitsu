package com.mitsu.app

import android.content.Context
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/** One downloadable on-device model (LiteRT-LM `.litertlm` bundle). */
data class CatalogModel(
    val name: String,
    val fileName: String,
    val url: String,
    val sizeBytes: Long,
    val blurb: String
) {
    fun sizeLabel(): String {
        val mb = sizeBytes / (1024.0 * 1024.0)
        return if (mb >= 1024) "%.2f GB".format(mb / 1024.0) else "%.0f MB".format(mb)
    }
}

object ModelStore {
    // Sizes/URLs verified against Hugging Face (litert-community mirrors).
    val CATALOG: List<CatalogModel> = listOf(
        CatalogModel(
            name = "Qwen3 0.6B — fast & small",
            fileName = "Qwen3-0.6B.litertlm",
            url = "https://huggingface.co/litert-community/Qwen3-0.6B/resolve/main/Qwen3-0.6B.litertlm",
            sizeBytes = 613_722_264L,
            blurb = "Everyday chat and commands. Fits almost any phone."
        ),
        CatalogModel(
            name = "Qwen2.5 1.5B — balanced",
            fileName = "Qwen2.5-1.5B.litertlm",
            url = "https://huggingface.co/litert-community/Qwen2.5-1.5B-Instruct/resolve/main/Qwen2.5-1.5B-Instruct_multi-prefill-seq_q8_ekv4096.litertlm",
            sizeBytes = 1_597_922_856L,
            blurb = "Noticeably smarter. Needs roughly 4 GB RAM free."
        ),
        CatalogModel(
            name = "SmolLM3 3B — best on-device",
            fileName = "SmolLM3-3B.litertlm",
            url = "https://huggingface.co/litert-community/SmolLM3-3B/resolve/main/SmolLM3-3B_q4_block32_ekv4096.litertlm",
            sizeBytes = 2_004_664_320L,
            blurb = "Best quality that fits a phone. Needs 6 GB+ RAM."
        )
    )

    fun modelsDir(ctx: Context): File =
        File(ctx.filesDir, "models").apply { mkdirs() }

    fun fileFor(ctx: Context, model: CatalogModel): File =
        File(modelsDir(ctx), model.fileName)

    fun isDownloaded(ctx: Context, model: CatalogModel): Boolean {
        val f = fileFor(ctx, model)
        return f.exists() && f.length() == model.sizeBytes
    }

    /** Blocking download on the calling thread (invoke off the UI thread). */
    fun download(
        ctx: Context,
        model: CatalogModel,
        onProgress: (Long, Long) -> Unit
    ): File {
        val dest = fileFor(ctx, model)
        val part = File(dest.parentFile, model.fileName + ".part")
        if (part.exists()) part.delete()
        var conn = URL(model.url).openConnection() as HttpURLConnection
        var redirects = 0
        while (conn.responseCode in 300..399 && redirects < 6) {
            val loc = conn.getHeaderField("Location") ?: break
            conn.disconnect()
            conn = URL(loc).openConnection() as HttpURLConnection
            redirects++
        }
        conn.connectTimeout = 30_000
        conn.readTimeout = 120_000
        conn.instanceFollowRedirects = true
        val total = conn.contentLengthLong.takeIf { it > 0 } ?: model.sizeBytes
        conn.inputStream.use { input ->
            part.outputStream().use { out ->
                val buf = ByteArray(256 * 1024)
                var done = 0L
                var lastReport = 0L
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    done += n
                    if (done - lastReport > 4 * 1024 * 1024) {
                        lastReport = done
                        onProgress(done, total)
                    }
                }
                onProgress(done, total)
            }
        }
        if (!part.renameTo(dest)) {
            part.copyTo(dest, overwrite = true)
            part.delete()
        }
        return dest
    }

    fun delete(ctx: Context, model: CatalogModel): Boolean =
        fileFor(ctx, model).delete()
}
