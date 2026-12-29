plugins {
    id("com.android.application")
}

android {
    namespace = "com.mitsu.app"
    compileSdk = 35
    buildFeatures { buildConfig = true }

    defaultConfig {
        applicationId = "com.mitsu.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 13
        versionName = "1.0.84"
    }

    buildTypes {
        release {
            // v1 sideload builds are debug-signed (installable APK from
            // GitHub releases). Play Store signing comes later.
            signingConfig = signingConfigs.getByName("debug")
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    // LiteRT-LM 0.21 ships Kotlin 2.4 metadata; AGP 9's built-in Kotlin
    // compiler is 2.2 — the metadata is forward-compatible for our use.
    tasks.withType<org.jetbrains.kotlin.gradle.tasks.KotlinCompile>().configureEach {
        compilerOptions {
            freeCompilerArgs.add("-Xskip-metadata-version-check")
        }
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
    implementation("com.google.ai.edge.litertlm:litertlm-android:0.21.0")
    implementation("androidx.security:security-crypto:1.1.0-alpha06")
    implementation("com.alphacephei:vosk-android:0.3.75")
}
