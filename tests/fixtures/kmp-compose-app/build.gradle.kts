plugins {
    kotlin("multiplatform") version "2.5.0"
    id("org.jetbrains.kotlin.plugin.compose") version "2.5.0"
    id("org.jetbrains.compose") version "1.13.0"
}

group = "org.example.kmpcomposesmoke"
version = "1.0.0"

val composeVersion = "1.13.0"

kotlin {
    macosArm64 {
        binaries {
            executable {
                entryPoint = "main"
                baseName = "SmokeComposeApp"
            }
        }
    }

    sourceSets {
        val macosArm64Main by getting {
            dependencies {
                implementation("org.jetbrains.compose.runtime:runtime:$composeVersion")
                implementation("org.jetbrains.compose.foundation:foundation:$composeVersion")
                implementation("org.jetbrains.compose.ui:ui:$composeVersion")
                implementation("org.jetbrains.compose.material3:material3:$composeVersion")
            }
        }
    }
}

composeCompiler {
    includeSourceInformation.set(false)
    includeTraceMarkers.set(false)
}
