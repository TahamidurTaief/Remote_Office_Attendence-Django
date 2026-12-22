(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.WebViewEnv = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  function detect(opts) {
    var input = opts && typeof opts === 'object' ? opts : {};
    var ua = typeof input.userAgent === 'string' ? input.userAgent : '';
    var isStandalone = Boolean(input.isStandalone);
    var isAndroid = /Android/i.test(ua);

    var isAndroidWebView =
      /SigntechApp/i.test(ua) ||
      ua.indexOf('; wv)') !== -1 ||
      (isAndroid && /Version\/\d+\.\d+\s+Chrome\//i.test(ua));

    if (isAndroidWebView) {
      return {
        kind: 'android_webview',
        message: 'If location or camera does not work, open phone Settings > Apps > this app > Permissions and allow them.'
      };
    }

    var isAndroidChrome =
      isAndroid &&
      /Chrome\//i.test(ua) &&
      !/SamsungBrowser/i.test(ua) &&
      !/EdgA\//i.test(ua) &&
      !/OPR\//i.test(ua);

    if (isStandalone && isAndroidChrome) {
      return {
        kind: 'twa_or_pwa',
        message: 'If location or camera does not work, open phone Settings > Apps > Chrome > Permissions and allow them.'
      };
    }

    return {
      kind: 'browser',
      message: 'If location or camera does not work, tap the lock icon in your address bar and allow them.'
    };
  }

  function explainGeoError(code, kind) {
    if (kind === 'android_webview') {
      if (code === 1) {
        return 'Location is blocked. Open phone Settings > Apps > this app > Permissions > Location and allow it.';
      }
      if (code === 2) {
        return 'Location is unavailable. Turn on Location on your phone, or open phone Settings > Apps > this app > Permissions > Location.';
      }
      if (code === 3) {
        return 'Location took too long. Step outside and try again, or check phone Settings > Apps > this app > Permissions > Location.';
      }
      return 'Location is needed. Open phone Settings > Apps > this app > Permissions > Location.';
    }

    if (kind === 'twa_or_pwa') {
      if (code === 1) {
        return 'Location is blocked. Open phone Settings > Apps > Chrome > Permissions > Location and allow it.';
      }
      if (code === 2) {
        return 'Location is unavailable. Turn on Location in your phone settings and try again.';
      }
      if (code === 3) {
        return 'Location took too long to respond. Step outside and try again.';
      }
      return 'Please turn on Location on your phone and try again.';
    }

    if (code === 1) {
      return 'Location is blocked. Tap the lock icon in your browser address bar and allow Location.';
    }
    if (code === 2) {
      return 'Location is unavailable. Turn on Location in your phone settings and try again.';
    }
    if (code === 3) {
      return 'Location took too long to respond. Step outside and try again.';
    }
    return 'Please turn on Location on your phone and allow it in your browser.';
  }

  return {
    detect: detect,
    explainGeoError: explainGeoError
  };
}));

if (typeof require !== 'undefined' && typeof module !== 'undefined' && require.main === module) {
  const assert = require('assert');
  const WebViewEnv = module.exports;

  // 1. Pixel WebView UA with "; wv)" -> android_webview
  const pixelWvUa =
    'Mozilla/5.0 (Linux; Android 14; Pixel 7 Build/AP2A.240805.005; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/127.0.6533.103 Mobile Safari/537.36';
  const wvRes = WebViewEnv.detect({
    userAgent: pixelWvUa,
    hasGeolocation: true,
    hasPermissionsApi: true,
    isStandalone: false
  });
  assert.strictEqual(wvRes.kind, 'android_webview');
  assert.ok(wvRes.message.length > 0);

  // 2. Android WebView via Version/x.x Chrome/ without "; wv)"
  const versionWvUa =
    'Mozilla/5.0 (Linux; Android 11; SM-A515F) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/120.0.0.0 Mobile Safari/537.36';
  assert.strictEqual(
    WebViewEnv.detect({ userAgent: versionWvUa, isStandalone: false }).kind,
    'android_webview'
  );

  // 3. Android Chrome with isStandalone: true -> twa_or_pwa
  const androidChromeUa =
    'Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.6533.103 Mobile Safari/537.36';
  const twaRes = WebViewEnv.detect({
    userAgent: androidChromeUa,
    hasGeolocation: true,
    hasPermissionsApi: true,
    isStandalone: true
  });
  assert.strictEqual(twaRes.kind, 'twa_or_pwa');

  // 4. Desktop Chrome UA -> browser
  const desktopChromeUa =
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36';
  assert.strictEqual(
    WebViewEnv.detect({ userAgent: desktopChromeUa, isStandalone: false }).kind,
    'browser'
  );

  // 5. Samsung Internet UA -> browser (even if isStandalone is true)
  const samsungUa =
    'Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/23.0 Chrome/115.0.0.0 Mobile Safari/537.36';
  assert.strictEqual(
    WebViewEnv.detect({ userAgent: samsungUa, isStandalone: true }).kind,
    'browser'
  );

  // 6. Empty or undefined userAgent -> browser, no crash
  assert.strictEqual(WebViewEnv.detect({ userAgent: '' }).kind, 'browser');
  assert.strictEqual(WebViewEnv.detect({ userAgent: undefined }).kind, 'browser');
  assert.strictEqual(WebViewEnv.detect().kind, 'browser');

  // 7. explainGeoError for codes 1, 2, 3 and android_webview vs browser
  const wvDenied = WebViewEnv.explainGeoError(1, 'android_webview');
  const browserDenied = WebViewEnv.explainGeoError(1, 'browser');
  assert.ok(wvDenied.includes('Open phone Settings > Apps > this app > Permissions > Location'));
  assert.notStrictEqual(wvDenied, browserDenied);
  assert.ok(WebViewEnv.explainGeoError(2, 'android_webview').includes('Settings > Apps > this app > Permissions > Location'));
  assert.ok(WebViewEnv.explainGeoError(3, 'browser').length > 0);

  console.log('Example output:', JSON.stringify(wvRes));
  console.log('All WebViewEnv tests passed.');
}
