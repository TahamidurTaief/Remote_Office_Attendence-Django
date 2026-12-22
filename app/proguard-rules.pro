# Keep WebView JavaScript interface methods
-keepclassmembers class bd.com.athome.attendence.twa.MainActivity$WebAppInterface {
    @android.webkit.JavascriptInterface <methods>;
}
-keepattributes JavascriptInterface
-keepattributes *Annotation*
