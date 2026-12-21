(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.DhakaTime = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var DHAKA_TZ = 'Asia/Dhaka';
  var DHAKA_OFFSET_MS = 6 * 60 * 60 * 1000;

  function pad2(n) {
    return n < 10 ? '0' + n : String(n);
  }

  function formatWithFixedOffset(date) {
    var shifted = new Date(date.getTime() + DHAKA_OFFSET_MS);
    return (
      shifted.getUTCFullYear() + '-' +
      pad2(shifted.getUTCMonth() + 1) + '-' +
      pad2(shifted.getUTCDate()) + 'T' +
      pad2(shifted.getUTCHours()) + ':' +
      pad2(shifted.getUTCMinutes())
    );
  }

  function toDhakaInputValue(isoString) {
    if (typeof isoString !== 'string') return '';
    var trimmed = isoString.trim();
    if (!trimmed) return '';

    var date = new Date(trimmed);
    if (Number.isNaN(date.getTime())) return '';

    try {
      if (typeof Intl !== 'undefined' && typeof Intl.DateTimeFormat === 'function') {
        var fmt = new Intl.DateTimeFormat('en-CA', {
          timeZone: DHAKA_TZ,
          year: 'numeric',
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
          hour12: false,
          hourCycle: 'h23'
        });
        var parts = fmt.formatToParts(date);
        var map = {};
        for (var i = 0; i < parts.length; i++) {
          map[parts[i].type] = parts[i].value;
        }
        if (map.year && map.month && map.day && map.hour && map.minute) {
          var hh = map.hour === '24' ? '00' : map.hour;
          return map.year + '-' + map.month + '-' + map.day + 'T' + hh + ':' + map.minute;
        }
      }
    } catch (_) {
      // Fallback to fixed +06:00 offset below
    }

    return formatWithFixedOffset(date);
  }

  function dhakaInputToIso(text) {
    if (typeof text !== 'string') return '';
    var trimmed = text.trim();
    if (!trimmed) return '';
    var match = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(trimmed);
    if (!match) return '';
    var sec = match[4] || '00';
    return match[1] + 'T' + match[2] + ':' + match[3] + ':' + sec + '+06:00';
  }

  return {
    toDhakaInputValue: toDhakaInputValue,
    dhakaInputToIso: dhakaInputToIso
  };
}));

if (typeof require !== 'undefined' && typeof module !== 'undefined' && require.main === module) {
  const assert = require('assert');
  const DhakaTime = module.exports;

  // 1. Standard UTC -> Dhaka (+06:00)
  const ex1 = DhakaTime.toDhakaInputValue('2026-12-20T12:10:00Z');
  assert.strictEqual(ex1, '2026-12-20T18:10');

  // 2. Crosses midnight in Dhaka (20:30Z -> next day 02:30)
  assert.strictEqual(
    DhakaTime.toDhakaInputValue('2026-12-20T20:30:00Z'),
    '2026-12-21T02:30'
  );

  // 3. Seconds and milliseconds dropped without errors
  assert.strictEqual(
    DhakaTime.toDhakaInputValue('2026-12-20T12:10:09.123Z'),
    '2026-12-20T18:10'
  );

  // 4. Empty / invalid inputs -> ''
  assert.strictEqual(DhakaTime.toDhakaInputValue(''), '');
  assert.strictEqual(DhakaTime.toDhakaInputValue(null), '');
  assert.strictEqual(DhakaTime.toDhakaInputValue(undefined), '');
  assert.strictEqual(DhakaTime.toDhakaInputValue('not-a-date'), '');

  // 5. dhakaInputToIso
  const ex2 = DhakaTime.dhakaInputToIso('2026-12-20T18:10');
  assert.strictEqual(ex2, '2026-12-20T18:10:00+06:00');
  assert.strictEqual(DhakaTime.dhakaInputToIso(''), '');
  assert.strictEqual(DhakaTime.dhakaInputToIso('bad'), '');

  console.log('Example output:', JSON.stringify({ toDhakaInputValue: ex1, dhakaInputToIso: ex2 }));
  console.log('All DhakaTime tests passed.');
}
