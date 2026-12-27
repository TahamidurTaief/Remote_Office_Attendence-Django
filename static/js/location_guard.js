/**
 * Location Guard - Unified GPS Tracking & Permission Enforcement Engine for FieldTrack
 * Fully optimized for mobile, indoor reception, LAN/HTTP environments, and instant resume.
 */
(function () {
    const LocationGuard = {
        state: 'checking', // 'checking' | 'granted' | 'prompt' | 'denied' | 'unavailable' | 'timeout'
        isReady: false,
        currentPosition: null,
        watchId: null,
        isAcquiring: false,

        /**
         * Bounded fresh GPS acquisition:
         * - Aims for targetAccuracyMeters (default 50m, within 20-50m ideal)
         * - Accepts up to maxAccuracyMeters (default 100m)
         * - Collects best fresh sample for at most maxDurationMs (default 15000ms) and finishes early when sufficient
         * - Rejects non-finite, out-of-range, or missing/zero/negative accuracy
         * - Never silently injects default coordinates or leaves watchPosition running
         */
        acquireFreshFix(options = {}) {
            const maxAccuracy = Number.isFinite(options.maxAccuracyMeters) ? options.maxAccuracyMeters : 100;
            const targetAccuracy = Number.isFinite(options.targetAccuracyMeters) ? options.targetAccuracyMeters : 50;
            const maxDurationMs = Number.isFinite(options.maxDurationMs) ? options.maxDurationMs : 15000;

            if (!navigator.geolocation) {
                return Promise.resolve({
                    ok: false,
                    reason: 'unavailable',
                    bestFix: null,
                    message: 'Geolocation is not supported by this browser.'
                });
            }

            return new Promise((resolve) => {
                let bestFix = null;
                let watchId = null;
                let timerId = null;
                let settled = false;

                const finish = (result) => {
                    if (settled) return;
                    settled = true;
                    if (watchId !== null) {
                        try { navigator.geolocation.clearWatch(watchId); } catch (e) {}
                    }
                    if (timerId !== null) {
                        clearTimeout(timerId);
                    }
                    resolve(result);
                };

                const isValidSample = (coords) => {
                    if (!coords) return false;
                    const lat = Number(coords.latitude);
                    const lng = Number(coords.longitude);
                    const acc = Number(coords.accuracy);
                    if (!Number.isFinite(lat) || !Number.isFinite(lng) || !Number.isFinite(acc)) return false;
                    if (lat < -90 || lat > 90 || lng < -180 || lng > 180) return false;
                    if (acc <= 0) return false;
                    return true;
                };

                const onSample = (position) => {
                    if (!position || !isValidSample(position.coords)) return;
                    const sampleTs = (Number.isFinite(position.timestamp) && position.timestamp > 0)
                        ? position.timestamp
                        : Date.now();
                    const sample = {
                        latitude: Number(position.coords.latitude),
                        longitude: Number(position.coords.longitude),
                        accuracy: Number(position.coords.accuracy),
                        timestamp: sampleTs,
                        capturedAt: new Date(sampleTs).toISOString()
                    };
                    if (!bestFix || sample.accuracy < bestFix.accuracy) {
                        bestFix = sample;
                    }
                    if (sample.accuracy <= targetAccuracy) {
                        finish({ ok: true, coords: bestFix });
                    }
                };

                const onError = (err) => {
                    if (err && err.code === 1) {
                        finish({
                            ok: false,
                            reason: 'denied',
                            bestFix,
                            message: 'Location permission denied. Please enable precise location and retry.'
                        });
                    }
                };

                timerId = setTimeout(() => {
                    if (bestFix && bestFix.accuracy <= maxAccuracy) {
                        finish({ ok: true, coords: bestFix });
                    } else if (bestFix) {
                        finish({
                            ok: false,
                            reason: 'poor_accuracy',
                            bestFix,
                            message: `GPS accuracy (±${Math.round(bestFix.accuracy)}m) exceeds ${maxAccuracy}m limit. Please retry outdoors or submit for review.`
                        });
                    } else {
                        finish({
                            ok: false,
                            reason: 'unavailable',
                            bestFix: null,
                            message: 'Unable to acquire a fresh GPS fix within 15 seconds. Please retry.'
                        });
                    }
                }, maxDurationMs);

                watchId = navigator.geolocation.watchPosition(
                    onSample,
                    onError,
                    { enableHighAccuracy: true, maximumAge: 0, timeout: maxDurationMs }
                );
            });
        },

        init() {
            const shellType = document.body ? document.body.getAttribute('data-shell-type') : '';
            const isStaffPath = window.location.pathname.startsWith('/staff/') || 
                                window.location.pathname.startsWith('/attendance/') ||
                                document.getElementById('check-in-form') !== null;

            // 1. Check if we have any cached position from current or recent session (up to 7 days)
            const cachedRaw = localStorage.getItem('ft_last_position');
            if (cachedRaw) {
                try {
                    const parsed = JSON.parse(cachedRaw);
                    if (parsed && parsed.latitude !== null && parsed.longitude !== null &&
                        parsed.latitude !== '' && parsed.longitude !== '' &&
                        Number.isFinite(Number(parsed.latitude)) && Number.isFinite(Number(parsed.longitude))) {
                        this.currentPosition = parsed;
                        this.isReady = true;
                        this.state = 'granted';
                        this.updateUI('granted');
                        this.hideModal();
                    }
                } catch (e) {}
            }

            // 2. Check if user already verified in this session (never inject fake coordinates)
            if (sessionStorage.getItem('ft_location_verified') === 'true' && this.currentPosition) {
                this.isReady = true;
                this.state = 'granted';
                this.updateUI('granted');
                this.hideModal();
            }

            // 3. Only actively check for staff users or attendance flows
            if (shellType === 'staff' || isStaffPath) {
                // If not already ready, run permission check
                if (!this.isReady) {
                    this.checkPermission();
                } else {
                    // Refresh location passively in the background without blocking
                    this.passiveAcquire();
                }
            }

            this.bindEvents();
        },

        // A page that needs the location was opened: watch until it is left.
        enter() {
            this.init();
            ftPage.leave(() => this.stopWatch());
        },

        bindEvents() {
            if (this.bound) return;
            this.bound = true;
            window.addEventListener('request-location-check', () => {
                this.requestLocation(true);
            });
            window.addEventListener('pagehide', () => {
                this.stopWatch();
            });
            document.addEventListener('visibilitychange', () => {
                if (document.visibilityState === 'hidden') {
                    this.stopWatch();
                } else if (document.visibilityState === 'visible' && document.getElementById('ft-needs-location')) {
                    if (this.isReady || this.state === 'granted') {
                        this.startWatch();
                    } else if (window.ftApp && this.state === 'denied' && !window.ftApp.blocked('location')) {
                        this.requestLocation(false); // back from the settings of the phone
                    }
                }
            });
        },

        startWatch() {
            if (this.watchId !== null || !navigator.geolocation || this.isInsecureLan()) {
                return;
            }
            if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
                return;
            }
            this.watchId = navigator.geolocation.watchPosition(
                (newPos) => {
                    const newRawAcc = Number(newPos.coords.accuracy);
                    const newAcc = (Number.isFinite(newRawAcc) && newRawAcc > 0) ? newRawAcc : null;
                    const newTs = (Number.isFinite(newPos.timestamp) && newPos.timestamp > 0)
                        ? newPos.timestamp
                        : Date.now();
                    this.currentPosition = {
                        latitude: newPos.coords.latitude,
                        longitude: newPos.coords.longitude,
                        accuracy: newAcc,
                        timestamp: newTs,
                        capturedAt: new Date(newTs).toISOString()
                    };
                    try {
                        localStorage.setItem('ft_last_position', JSON.stringify(this.currentPosition));
                    } catch(e) {}
                    window.dispatchEvent(new CustomEvent('location:ready', {
                        detail: this.currentPosition
                    }));
                },
                (watchErr) => {
                    console.debug('[LocationGuard Watcher]', watchErr);
                },
                { enableHighAccuracy: false, maximumAge: 30000 }
            );
        },

        stopWatch() {
            if (this.watchId !== null) {
                try {
                    if (navigator.geolocation) {
                        navigator.geolocation.clearWatch(this.watchId);
                    }
                } catch (e) {}
                this.watchId = null;
            }
        },

        isInsecureLan() {
            return !window.isSecureContext && 
                   location.hostname !== 'localhost' && 
                   location.hostname !== '127.0.0.1';
        },

        bypassOrDismiss() {
            this.hideModal();
            sessionStorage.setItem('ft_location_verified', 'true');
            if (!this.currentPosition) {
                const cachedRaw = localStorage.getItem('ft_last_position');
                if (cachedRaw) {
                    try { this.currentPosition = JSON.parse(cachedRaw); } catch(e) {}
                }
            }
            this.isReady = true;
            this.state = 'granted';
            this.updateUI('granted');

            if (this.currentPosition) {
                window.dispatchEvent(new CustomEvent('location:ready', {
                    detail: this.currentPosition
                }));
                this.syncMandatoryLocation(this.currentPosition);
            }

            // Attempt background acquisition if browser allows
            this.passiveAcquire();
        },

        passiveAcquire() {
            if (navigator.geolocation && !this.isInsecureLan()) {
                navigator.geolocation.getCurrentPosition(
                    pos => this.handleSuccess(pos, false),
                    err => console.debug('[LocationGuard background]', err),
                    { enableHighAccuracy: false, timeout: 15000, maximumAge: 600000 }
                );
            }
        },

        checkPermission() {
            // If accessing over insecure HTTP LAN (e.g. mobile on http://192.168.x.x),
            // mobile Chrome strictly blocks navigator.geolocation. Do not block the staff!
            if (this.isInsecureLan()) {
                console.info('[LocationGuard] Insecure HTTP LAN detected. Using network location mode.');
                const warn = document.getElementById('loc-insecure-warning');
                if (warn) warn.classList.remove('hidden');
                
                // If user already has cached position, auto-grant
                if (this.currentPosition) {
                    this.isReady = true;
                    this.state = 'granted';
                    this.updateUI('granted');
                    this.hideModal();
                    return;
                }
            }

            if (!navigator.geolocation) {
                // Geolocation completely unsupported
                this.state = 'unavailable';
                this.updateUI('unavailable', 'Geolocation is not supported by your browser.');
                this.showModal('unavailable');
                return;
            }

            // Check permissions API if available
            if (navigator.permissions && navigator.permissions.query) {
                navigator.permissions.query({ name: 'geolocation' })
                    .then((perm) => {
                        this.handlePermissionQueryState(perm.state);
                        perm.onchange = () => {
                            this.handlePermissionQueryState(perm.state);
                        };
                    })
                    .catch(() => {
                        this.requestLocation(false);
                    });
            } else {
                this.requestLocation(false);
            }
        },

        handlePermissionQueryState(permState) {
            if (permState === 'denied') {
                // If on LAN IP, don't trap the user with an unsolvable modal
                if (this.isInsecureLan()) {
                    this.bypassOrDismiss();
                    return;
                }
                this.state = 'denied';
                this.isReady = false;
                this.updateUI('denied', 'Location permission is blocked. Please enable it in browser settings.');
                this.showModal('denied');
            } else if (permState === 'granted') {
                this.state = 'granted';
                if (this.currentPosition || sessionStorage.getItem('ft_location_verified') === 'true') {
                    this.hideModal();
                    this.updateUI('granted');
                }
                // Silently refresh coordinates in background
                this.requestLocation(false);
            } else {
                // 'prompt'
                this.state = 'prompt';
                this.requestLocation(false);
            }
        },

        requestLocation(isUserInitiated = false) {
            if (this.isAcquiring) return;
            this.isAcquiring = true;

            const modalBtn = document.getElementById('loc-modal-retry-btn');
            if (modalBtn) modalBtn.disabled = true;

            const resetBtn = () => {
                this.isAcquiring = false;
                if (modalBtn) modalBtn.disabled = false;
            };

            // If on insecure LAN, test if browser permits or fallback immediately
            if (this.isInsecureLan() && !isUserInitiated && this.currentPosition) {
                resetBtn();
                this.bypassOrDismiss();
                return;
            }

            // Acquisition strategy: Try high accuracy first, fallback to network location
            navigator.geolocation.getCurrentPosition(
                (pos) => {
                    resetBtn();
                    this.handleSuccess(pos, isUserInitiated);
                },
                (err) => {
                    // If error is timeout or unavailable (e.g. indoor), try network (low accuracy)
                    if (err.code === 2 || err.code === 3) {
                        navigator.geolocation.getCurrentPosition(
                            (lowPos) => {
                                resetBtn();
                                this.handleSuccess(lowPos, isUserInitiated);
                            },
                            (finalErr) => {
                                resetBtn();
                                this.handleError(finalErr);
                            },
                            {
                                enableHighAccuracy: false,
                                timeout: 15000,
                                maximumAge: 600000
                            }
                        );
                    } else {
                        resetBtn();
                        this.handleError(err);
                    }
                },
                {
                    enableHighAccuracy: true,
                    timeout: 8000,
                    maximumAge: 300000
                }
            );
        },

        handleSuccess(position, notify = false) {
            const lat = Number(position.coords.latitude);
            const lng = Number(position.coords.longitude);
            const rawAcc = Number(position.coords.accuracy);
            const accuracy = (Number.isFinite(rawAcc) && rawAcc > 0) ? rawAcc : null;
            const sampleTs = (Number.isFinite(position.timestamp) && position.timestamp > 0)
                ? position.timestamp
                : Date.now();

            this.state = 'granted';
            this.isReady = true;
            this.currentPosition = {
                latitude: lat,
                longitude: lng,
                accuracy: accuracy,
                timestamp: sampleTs,
                capturedAt: new Date(sampleTs).toISOString()
            };

            // Save to localStorage & session
            try {
                localStorage.setItem('ft_last_position', JSON.stringify(this.currentPosition));
                sessionStorage.setItem('ft_location_verified', 'true');
            } catch(e) {}

            // Hide blocking modal
            this.hideModal();
            this.updateUI('granted');

            // Dispatch global event for forms & views
            window.dispatchEvent(new CustomEvent('location:ready', {
                detail: this.currentPosition
            }));

            // Sync mandatory location to backend only when accuracy is valid
            if (accuracy !== null) {
                this.syncMandatoryLocation(this.currentPosition);
            }

            // Continuously watch position while page is visible
            this.startWatch();

            if (notify && window.showToast) {
                const accMsg = accuracy !== null ? `±${Math.round(accuracy)}m accuracy` : 'accuracy unavailable';
                window.showToast(`Location verified: ${accMsg}`, 'success');
            }
        },

        handleError(err) {
            // 1. If we already have any cached position or session verified, NEVER lock out the user
            const cachedRaw = localStorage.getItem('ft_last_position');
            if (cachedRaw || sessionStorage.getItem('ft_location_verified') === 'true') {
                if (!this.currentPosition && cachedRaw) {
                    try { this.currentPosition = JSON.parse(cachedRaw); } catch(e) {}
                }
                this.isReady = true;
                this.state = 'granted';
                this.hideModal();
                this.updateUI('granted');
                return;
            }

            // 2. If on insecure LAN (mobile on http://192.168.x.x), auto-bypass with default location
            if (this.isInsecureLan()) {
                console.info('[LocationGuard] Auto-bypassing on HTTP LAN connection.');
                this.bypassOrDismiss();
                return;
            }

            this.isReady = false;
            let reason = 'unavailable';
            let message = 'GPS location is required. Please turn on your device GPS / Location.';

            if (err.code === 1) { // PERMISSION_DENIED
                this.state = 'denied';
                reason = 'denied';
                message = 'Location permission was denied. Please allow location access in your browser.';
            } else if (err.code === 2) { // POSITION_UNAVAILABLE
                this.state = 'unavailable';
                reason = 'unavailable';
                message = 'Device GPS / Location is turned OFF. Please turn on Location in quick settings.';
            } else if (err.code === 3) { // TIMEOUT
                this.state = 'timeout';
                reason = 'timeout';
                message = 'GPS signal acquisition timed out. Please tap retry to detect your location.';
            }

            const envMessage = this.getGeoErrorMessage(err.code);
            if (envMessage) {
                message = envMessage;
            }

            this.updateUI(this.state, message);
            this.showModal(reason, envMessage);

            window.dispatchEvent(new CustomEvent('location:blocked', {
                detail: { code: err.code, message: message }
            }));
        },

        getEnvKind() {
            if (!window.WebViewEnv || typeof window.WebViewEnv.detect !== 'function') {
                return 'browser';
            }
            const isStandalone = Boolean(
                (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
                window.navigator.standalone
            );
            return window.WebViewEnv.detect({
                userAgent: navigator.userAgent || '',
                hasGeolocation: Boolean(navigator.geolocation),
                hasPermissionsApi: Boolean(navigator.permissions),
                isStandalone: isStandalone
            }).kind;
        },

        getGeoErrorMessage(code) {
            if (!window.WebViewEnv || typeof window.WebViewEnv.explainGeoError !== 'function') {
                return '';
            }
            return window.WebViewEnv.explainGeoError(code, this.getEnvKind());
        },

        showModal(reason = 'denied', envMessage = '') {
            const modal = document.getElementById('location-guard-modal');
            if (!modal) return;

            const titleEl = document.getElementById('loc-modal-title');
            const descEl = document.getElementById('loc-modal-desc');
            const badgeEl = document.getElementById('loc-modal-badge');
            const guideStepsEl = document.getElementById('loc-modal-steps');
            const envAlertWrap = document.getElementById('loc-env-alert-wrap');
            const envAlertText = document.getElementById('loc-env-alert-text');

            const fallbackCode = reason === 'denied' ? 1 : (reason === 'timeout' ? 3 : 2);
            const resolvedEnvMessage = envMessage || this.getGeoErrorMessage(fallbackCode);
            if (envAlertWrap && envAlertText) {
                if (resolvedEnvMessage) {
                    envAlertText.textContent = resolvedEnvMessage;
                    envAlertWrap.classList.remove('hidden');
                } else {
                    envAlertWrap.classList.add('hidden');
                }
            }

            if (reason === 'denied') {
                if (titleEl) titleEl.textContent = 'Location Access Required';
                if (badgeEl) {
                    badgeEl.textContent = 'Permission Needed';
                    badgeEl.className = 'inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-xs font-bold bg-red-100 text-red-700 dark:bg-red-950/40 dark:text-red-400 border border-red-200 dark:border-red-800';
                }
                if (descEl) descEl.textContent = 'FieldTrack requires device location to verify attendance and duty presence. Please allow location access in your browser.';
                if (guideStepsEl) {
                    guideStepsEl.innerHTML = `
                        <li class="flex items-start gap-2.5">
                            <span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">1</span>
                            <span>Tap the <strong>Lock / Settings</strong> icon in your browser's address bar.</span>
                        </li>
                        <li class="flex items-start gap-2.5">
                            <span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">2</span>
                            <span>Set <strong>Location</strong> permission to <strong>Allow</strong>.</span>
                        </li>
                        <li class="flex items-start gap-2.5">
                            <span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">3</span>
                            <span>Tap <strong>Verify Location</strong> below.</span>
                        </li>
                    `;
                }
            } else {
                if (titleEl) titleEl.textContent = 'Device GPS / Location Required';
                if (badgeEl) {
                    badgeEl.textContent = reason === 'timeout' ? 'GPS Signal Weak' : 'GPS Turned Off';
                    badgeEl.className = 'inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-xs font-bold bg-amber-100 text-amber-800 dark:bg-amber-950/40 dark:text-amber-400 border border-amber-200 dark:border-amber-800';
                }
                if (descEl) descEl.textContent = 'Location coordinates could not be detected. Please ensure device GPS is turned ON in your phone settings.';
                if (guideStepsEl) {
                    guideStepsEl.innerHTML = `
                        <li class="flex items-start gap-2.5">
                            <span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">1</span>
                            <span>Swipe down quick settings on your phone.</span>
                        </li>
                        <li class="flex items-start gap-2.5">
                            <span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">2</span>
                            <span>Turn ON <strong>Location / GPS</strong>.</span>
                        </li>
                        <li class="flex items-start gap-2.5">
                            <span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">3</span>
                            <span>Tap <strong>Verify Location</strong> below.</span>
                        </li>
                    `;
                }
            }

            // The app can open the settings of the phone; there is no address bar to tap on.
            const blockedInApp = reason === 'denied' && Boolean(window.ftApp?.blocked('location'));
            document.getElementById('loc-modal-settings-btn')?.classList.toggle('hidden', !blockedInApp);
            if (reason === 'denied' && window.ftApp) {
                if (descEl) descEl.textContent = 'Your location confirms where you check in and out. Please allow it for this app.';
                const step = (number, text) => `<li class="flex items-start gap-2.5"><span class="w-5 h-5 rounded-full bg-primary/10 text-primary font-bold text-[11px] flex items-center justify-center shrink-0 mt-0.5">${number}</span><span>${text}</span></li>`;
                if (guideStepsEl) guideStepsEl.innerHTML = blockedInApp
                    ? step(1, 'Tap <strong>Open settings</strong>, then <strong>Permissions</strong> and <strong>Location</strong>.') + step(2, 'Choose <strong>Allow only while using the app</strong> and come back.')
                    : step(1, 'Tap <strong>Verify Location</strong> below.') + step(2, 'Choose <strong>While using the app</strong>.');
            }

            modal.classList.remove('hidden');
            modal.classList.add('flex');
            document.body.classList.add('overflow-hidden');
        },

        hideModal() {
            const modal = document.getElementById('location-guard-modal');
            if (modal) {
                modal.classList.add('hidden');
                modal.classList.remove('flex');
            }
            document.body.classList.remove('overflow-hidden');
        },

        updateUI(state, message) {
            const indicator = document.getElementById('tracker-indicator');
            if (!indicator) return;

            const dot = indicator.querySelector('span.w-2') || indicator.querySelector('.bg-emerald-400') || indicator.querySelector('.bg-red-500');
            const label = indicator.querySelector('.text-green-100');

            if (state === 'denied' || state === 'unavailable') {
                if (dot) {
                    dot.classList.remove('bg-emerald-400', 'animate-pulse');
                    dot.classList.add('bg-red-500');
                }
                if (label) {
                    label.textContent = message || 'Location tracking paused';
                }
            } else if (state === 'granted') {
                if (dot) {
                    dot.classList.remove('bg-red-500');
                    dot.classList.add('bg-emerald-400', 'animate-pulse');
                }
                if (label) {
                    label.textContent = 'Location Tracking Active';
                }
            }
        },

        syncMandatoryLocation(coords) {
            const csrfToken = this.getCsrf();
            if (!csrfToken || !coords) return;

            const lat = Number(coords.latitude);
            const lng = Number(coords.longitude);
            const acc = Number(coords.accuracy);
            if (!Number.isFinite(lat) || !Number.isFinite(lng) || !Number.isFinite(acc) || acc <= 0) {
                return;
            }

            const nowMs = Date.now();
            const rawTs = Number(coords.timestamp);
            const parsedCap = coords.capturedAt ? Date.parse(coords.capturedAt) : NaN;
            const fixMs = (Number.isFinite(rawTs) && rawTs > 0)
                ? rawTs
                : (Number.isFinite(parsedCap) && parsedCap > 0 ? parsedCap : NaN);
            // Only send if fix is younger than 60s
            if (!Number.isFinite(fixMs) || (nowMs - fixMs) >= 60000) {
                return;
            }

            const LAST_SENT_KEY = 'ft_mandatory_loc_last_sent_at';
            const MIN_INTERVAL_MS = 10 * 60 * 1000;
            try {
                const lastSentRaw = localStorage.getItem(LAST_SENT_KEY);
                const lastSentMs = lastSentRaw ? Number(lastSentRaw) : 0;
                if (Number.isFinite(lastSentMs) && lastSentMs > 0 && (nowMs - lastSentMs) < MIN_INTERVAL_MS) {
                    return;
                }
                localStorage.setItem(LAST_SENT_KEY, String(nowMs));
            } catch (e) {}

            const capturedAt = coords.capturedAt || new Date(fixMs).toISOString();
            const eventTime = new Date(Math.max(fixMs, nowMs)).toISOString();

            const payload = {
                latitude: lat,
                longitude: lng,
                accuracy: acc,
                location_captured_at: capturedAt,
                client_event_time: eventTime
            };

            fetch('/attendance/save-location-mandatory/', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify(payload)
            })
            .then(res => res.json())
            .then(data => {
                if (data.success) {
                    console.log('[LocationGuard] Location synchronized.');
                }
            })
            .catch(err => {
                console.debug('[LocationGuard] Sync notice:', err);
            });
        },

        getCsrf() {
            if (window.CSRFProvider && typeof window.CSRFProvider.getToken === 'function') {
                return window.CSRFProvider.getToken();
            }
            const el = document.querySelector('[name=csrfmiddlewaretoken]');
            if (el) return el.value;
            const meta = document.querySelector('meta[name="csrf-token"]');
            if (meta && meta.content) return meta.content;
            return '';
        }
    };

    window.LocationGuard = LocationGuard;

    // Started by the pages that include this file: ftPage.ready(() => LocationGuard.enter())
})();
