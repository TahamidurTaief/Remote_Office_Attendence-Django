package bd.com.athome.attendence.twa;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/** The rules that need no phone. */
public class RulesTest {
    private static final String BASE = "https://trackme.signtechlimited.com";

    @Test
    public void onlyOurServerIsTrusted() {
        assertTrue(AppUrls.isTrusted(BASE + "/staff/home/?a=1#b", BASE));
        for (String url : new String[]{null, "", "about:blank", "http://trackme.signtechlimited.com/", "https://signtechlimited.com/",
                "https://trackme.signtechlimited.com.evil.com/", "https://evil.com/trackme.signtechlimited.com", "https://evil.com\\@trackme.signtechlimited.com/",
                "https://trackme.signtechlimited.com@evil.com/", "https://user@trackme.signtechlimited.com/", "https://trackme.signtechlimited.com:8443/",
                "javascript:alert(1)", "file:///android_asset/offline.html", "blob:" + BASE + "/x", "data:text/html,x"}) {
            assertFalse(url, AppUrls.isTrusted(url, BASE));
        }
    }

    @Test
    public void linksFromNotificationsStayWithUs() {
        assertEquals(AppUrls.BASE + "/staff/my-tasks/?task=7", AppUrls.resolve(" /staff/my-tasks/?task=7 "));
        assertEquals(AppUrls.HOME, AppUrls.resolve(AppUrls.HOME));
        for (String link : new String[]{null, "", "//evil.com/", "/\\evil.com", "https://evil.com/", "staff/home/", "intent://x"}) {
            assertNull(link, AppUrls.resolve(link));
        }
    }

    @Test
    public void aRefusalIsFinalWhenAndroidStopsAsking() {
        assertEquals(1, Permissions.afterRefusal(0, true));  // refused once
        assertEquals(2, Permissions.afterRefusal(1, false)); // refused again: no more questions
        assertEquals(1, Permissions.afterRefusal(0, false)); // swiped away, or refused in an earlier version of the app
        assertEquals(1, Permissions.afterRefusal(2, true));  // allowed to ask again in the settings
    }

    @Test
    public void fileNamesAreMadeSafe() {
        assertEquals("report 2026.xlsx", FileSaver.cleanName("report 2026.xlsx"));
        assertEquals("_.._etc_passwd", FileSaver.cleanName("/../etc/passwd"));
        assertEquals("htaccess", FileSaver.cleanName("..htaccess"));
        assertEquals("download", FileSaver.cleanName(null));
        assertEquals("download", FileSaver.cleanName("..."));
        String longName = FileSaver.cleanName(new String(new char[300]).replace('\0', 'a') + ".pdf");
        assertEquals(120, longName.length());
        assertTrue(longName.endsWith(".pdf"));
    }

    @Test
    public void fileTypesAreMadeSafe() {
        assertEquals("text/plain", FileSaver.cleanType("text/plain;charset=utf-8"));
        assertEquals("application/octet-stream", FileSaver.cleanType("nonsense"));
        assertEquals("application/octet-stream", FileSaver.cleanType(null));
    }

    @Test
    public void everyKindOfNewsHasItsChannel() {
        assertEquals("announcements", Channels.forType("notice"));
        assertEquals("attendance", Channels.forType("missing"));
        assertEquals("tasks", Channels.forType("task_assigned"));
        assertEquals("tasks", Channels.forType(""));
    }
}
