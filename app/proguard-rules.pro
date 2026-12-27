# Pages call these methods by name
-keepclassmembers class bd.com.athome.attendence.twa.AppBridge {
    @android.webkit.JavascriptInterface <methods>;
}
-keepattributes JavascriptInterface
-keepattributes *Annotation*
