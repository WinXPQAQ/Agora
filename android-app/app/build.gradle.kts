plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.aicorp.agora"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.aicorp.agora"
        minSdk = 26
        targetSdk = 34
        versionCode = 5
        versionName = "1.0.4"
    }

    signingConfigs {
        create("release") {
            val ksPath = System.getenv("AGORA_KEYSTORE_PATH") ?: "/home/xp/ai-corp/hq/data/releases/agora-release.jks"
            val ksPass = System.getenv("AGORA_KEYSTORE_PASS") ?: ""
            if (file(ksPath).exists() && ksPass.isNotEmpty()) {
                storeFile = file(ksPath)
                storePassword = ksPass
                keyAlias = "agora"
                keyPassword = ksPass
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            val rel = signingConfigs.getByName("release")
            if (rel.storeFile?.exists() == true) {
                signingConfig = rel
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.1")
    implementation("androidx.webkit:webkit:1.11.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
}
