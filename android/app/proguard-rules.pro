# LiteRT-LM and Vosk load native libraries via JNI; keep their entry points.
-keep class com.google.ai.edge.litertlm.** { *; }
-keep class org.vosk.** { *; }
-dontwarn org.vosk.**
