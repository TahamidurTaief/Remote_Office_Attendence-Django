(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.PunchDraft = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var STORAGE_KEY = 'ft_punch_draft';
  var MAX_AGE_MS = 10 * 60 * 1000;

  function resolveStorage(storage) {
    if (storage && typeof storage.getItem === 'function') {
      return storage;
    }
    try {
      if (typeof window !== 'undefined' && window.sessionStorage) {
        return window.sessionStorage;
      }
    } catch (_) {
      return null;
    }
    return null;
  }

  function pickAllowedDraft(draft, now) {
    var src = draft && typeof draft === 'object' ? draft : {};
    var ts = typeof now === 'number' && Number.isFinite(now)
      ? now
      : (typeof src.savedAt === 'number' && Number.isFinite(src.savedAt) ? src.savedAt : Date.now());

    return {
      userId: src.userId !== undefined ? src.userId : null,
      type: src.type || 'office',
      note: typeof src.note === 'string' ? src.note : '',
      projectId: src.projectId !== undefined ? src.projectId : (src.project_id !== undefined ? src.project_id : null),
      sync_uuid: src.sync_uuid || null,
      savedAt: ts
    };
  }

  function save(draft, storage, now) {
    var store = resolveStorage(storage);
    if (!store) return null;
    var clean = pickAllowedDraft(draft, now);
    try {
      store.setItem(STORAGE_KEY, JSON.stringify(clean));
      return clean;
    } catch (_) {
      return null;
    }
  }

  function clear(storage) {
    var store = resolveStorage(storage);
    if (!store) return;
    try {
      store.removeItem(STORAGE_KEY);
    } catch (_) {
      // Ignore storage errors (private mode / restricted environment)
    }
  }

  function load(now, userIdOrStorage, maybeStorage) {
    var userId = userIdOrStorage;
    var storage = maybeStorage;
    if (userIdOrStorage && typeof userIdOrStorage === 'object' && typeof userIdOrStorage.getItem === 'function') {
      storage = userIdOrStorage;
      userId = undefined;
    }

    var store = resolveStorage(storage);
    if (!store) return null;

    var raw;
    try {
      raw = store.getItem(STORAGE_KEY);
    } catch (_) {
      return null;
    }
    if (!raw) return null;

    var parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (_) {
      clear(store);
      return null;
    }

    if (!parsed || typeof parsed !== 'object') {
      clear(store);
      return null;
    }

    if (parsed.userId === undefined || parsed.userId === null) {
      return null;
    }
    if (userId !== undefined && parsed.userId !== userId) {
      return null;
    }

    var currentNow = typeof now === 'number' && Number.isFinite(now) ? now : Date.now();
    if (typeof parsed.savedAt !== 'number' || !Number.isFinite(parsed.savedAt)) {
      return null;
    }
    var age = currentNow - parsed.savedAt;
    if (age < 0 || age >= MAX_AGE_MS) {
      return null;
    }

    return {
      userId: parsed.userId,
      type: parsed.type || 'office',
      note: typeof parsed.note === 'string' ? parsed.note : '',
      projectId: parsed.projectId !== undefined ? parsed.projectId : null,
      sync_uuid: parsed.sync_uuid || null,
      savedAt: parsed.savedAt
    };
  }

  return {
    STORAGE_KEY: STORAGE_KEY,
    MAX_AGE_MS: MAX_AGE_MS,
    save: save,
    load: load,
    clear: clear
  };
}));

if (typeof require !== 'undefined' && typeof module !== 'undefined' && require.main === module) {
  const assert = require('assert');
  const PunchDraft = module.exports;

  function makeFakeStorage() {
    const data = Object.create(null);
    return {
      getItem(k) { return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null; },
      setItem(k, v) { data[k] = String(v); },
      removeItem(k) { delete data[k]; }
    };
  }

  const t0 = 1700000000000;
  const storage = makeFakeStorage();

  // 1. Save with extra disallowed fields (photo, latitude, longitude) -> stripped
  const saved = PunchDraft.save(
    {
      userId: 1,
      type: 'field',
      note: 'Client site visit',
      projectId: 42,
      sync_uuid: 'a',
      photo: 'data:image/jpeg;base64,SECRET',
      latitude: 23.8103,
      longitude: 90.4125
    },
    storage,
    t0
  );
  assert.strictEqual(saved.photo, undefined);
  assert.strictEqual(saved.latitude, undefined);
  assert.strictEqual(saved.longitude, undefined);

  // 2. Load within 2 minutes -> returns draft without any coords/photo
  const loaded2m = PunchDraft.load(t0 + 2 * 60 * 1000, storage);
  assert.deepStrictEqual(loaded2m, {
    userId: 1,
    type: 'field',
    note: 'Client site visit',
    projectId: 42,
    sync_uuid: 'a',
    savedAt: t0
  });

  // 3. Load with matching vs mismatched userId
  assert.strictEqual(PunchDraft.load(t0 + 2 * 60 * 1000, 1, storage).sync_uuid, 'a');
  assert.strictEqual(PunchDraft.load(t0 + 2 * 60 * 1000, 999, storage), null);

  // 4. Load at 11 minutes -> null (expired)
  assert.strictEqual(PunchDraft.load(t0 + 11 * 60 * 1000, 1, storage), null);

  // 5. Clear removes key
  PunchDraft.clear(storage);
  assert.strictEqual(storage.getItem(PunchDraft.STORAGE_KEY), null);
  assert.strictEqual(PunchDraft.load(t0 + 1000, 1, storage), null);

  // 6. Throwing storage (quota / private mode) -> no crash, load returns null
  const throwingStorage = {
    getItem() { throw new Error('SecurityError'); },
    setItem() { throw new Error('QuotaExceededError'); },
    removeItem() { throw new Error('SecurityError'); }
  };
  assert.strictEqual(PunchDraft.save({ userId: 1, type: 'office', sync_uuid: 'b' }, throwingStorage, t0), null);
  assert.strictEqual(PunchDraft.load(t0 + 1000, 1, throwingStorage), null);
  PunchDraft.clear(throwingStorage);

  // 7. Invalid JSON in storage -> load returns null and clears key
  storage.setItem(PunchDraft.STORAGE_KEY, '{not-valid-json');
  assert.strictEqual(PunchDraft.load(t0 + 1000, 1, storage), null);
  assert.strictEqual(storage.getItem(PunchDraft.STORAGE_KEY), null);

  console.log('Example output:', JSON.stringify(loaded2m));
  console.log('All PunchDraft tests passed.');
}
