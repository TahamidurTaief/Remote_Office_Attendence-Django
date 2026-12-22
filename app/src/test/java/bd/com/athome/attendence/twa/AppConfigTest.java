package bd.com.athome.attendence.twa;

import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

public class AppConfigTest {
    @Test
    public void trustedHostAndHomeUrlAreValid() {
        assertEquals("trackme.signtechlimited.com", MainActivity.TRUSTED_HOST);
        assertEquals("https://trackme.signtechlimited.com/staff/home/", MainActivity.HOME_URL);
        assertTrue(MainActivity.HOME_URL.startsWith("https://"));
    }
}
