# CRM inbound API: website enquiries become leads

Used by signtechlimited.com, display.signtechlimited.com and signtechemart.com.

| | |
|---|---|
| Address | `POST https://trackme.signtechlimited.com/api/crm/inbound/leads/` |
| Health | `GET /api/crm/inbound/health/` answers `200 {"status": "ok"}` when the application and its database work |
| Body | JSON, UTF-8, at most 32 KB |
| Limit | 20 requests a minute per key and address, then `429` with `Retry-After` |

## 1. Create a key

Settings → Integrations (Website keys). Choose the business unit and the lead source; every lead of
this key lands there, whatever the request says. The secret is shown **once**. **New secret** replaces
it, and the old one keeps working for 24 hours. **Send test lead** checks the way from the key to the lead list.

The secret belongs on the web server, in an environment variable. **Never put it into JavaScript or HTML**:
everybody could read it and send leads in your name. The visitor's browser posts to your own site, and
your site signs and forwards the request.

## 2. Sign the request

| Header | Value |
|---|---|
| `Content-Type` | `application/json` |
| `X-CRM-Key` | the key id, `crm_…` |
| `X-CRM-Timestamp` | Unix time in seconds, at most 5 minutes off |
| `X-CRM-Nonce` | random, 16–80 characters of `A-Z a-z 0-9 _ -`, never used twice |
| `X-CRM-Signature` | hex HMAC-SHA256 of `timestamp + "." + nonce + "." + body` with the secret |
| `Idempotency-Key` | optional, up to 100 characters: one value per form submission, kept the same when you retry |

Sign the exact bytes you send. A retry needs a new nonce, timestamp and signature, and the same `Idempotency-Key`.

## 3. Fields

| Field | |
|---|---|
| `name` | required, up to 150 characters |
| `phone`, `email` | at least one of them; Bangladeshi numbers in any spelling |
| `company`, `city`, `address`, `message` | up to 200, 80, 300 and 5000 characters |
| `budget` | number in taka |
| `has_whatsapp`, `consent` | `true` or `false` |
| `details` | object with the extra questions of the business unit (Settings → CRM → Units), e.g. `{"model": "OH75A"}` |
| `utm` | object: `utm_source`, `utm_medium`, `utm_campaign`, `utm_term`, `utm_content`, `page`, `referrer` |
| `website_url` | hidden field for robots. Send it as your form received it; people leave it empty |

Longer texts are cut, HTML is removed, unknown fields are ignored.

## 4. Answers

| Status | Body | Meaning |
|---|---|---|
| 201 | `{"status": "received"}` | stored |
| 200 | `{"status": "received"}` | already stored: a repeat of an earlier submission or an open lead of the same person |
| 400 | `invalid_json`, `invalid_idempotency_key` | mistake in the request |
| 401 | `unauthorized` | key, signature, time or nonce is wrong. The answer does not say which |
| 409 | `replayed` | this nonce was used before |
| 413 / 415 | `too_large` / `json_only` | |
| 422 | `invalid_fields` with `fields` | e.g. `{"phone": "phone_or_email_required"}` |
| 429 | `too_many_requests` | wait for `Retry-After` seconds |
| 503 | `try_again` | nothing was stored; send it again |

Retry on 429, 503 and network errors only. Show the visitor your thank-you page after 200 and 201.

## 5. Examples

These three run in the test suite exactly as printed. In another language follow the same steps: sign `timestamp.nonce.body`
with HMAC-SHA256 and send exactly the bytes you signed.

Shell, with `CRM_KEY` and `CRM_SECRET` in the environment:

```bash
BODY='{"name":"Karim","phone":"01711-000001","message":"Need two outdoor displays","details":{"model":"OH75A"}}'
STAMP=$(date +%s); NONCE=$(openssl rand -hex 16)
SIGN=$(printf '%s.%s.%s' "$STAMP" "$NONCE" "$BODY" | openssl dgst -sha256 -hmac "$CRM_SECRET" -hex | sed 's/^.* //')
curl -sS https://trackme.signtechlimited.com/api/crm/inbound/leads/ \
  -H 'Content-Type: application/json' -H "X-CRM-Key: $CRM_KEY" -H "X-CRM-Timestamp: $STAMP" \
  -H "X-CRM-Nonce: $NONCE" -H "X-CRM-Signature: $SIGN" --data-binary "$BODY"
```

Python (server side of the form, no packages needed):

```python
import hashlib, hmac, json, os, secrets, time, urllib.error, urllib.request


def send_lead(lead, submission_id):
    body = json.dumps(lead, ensure_ascii=False).encode()
    stamp, nonce = str(int(time.time())), secrets.token_hex(16)
    sign = hmac.new(os.environ['CRM_SECRET'].encode(), f'{stamp}.{nonce}.'.encode() + body, hashlib.sha256).hexdigest()
    request = urllib.request.Request('https://trackme.signtechlimited.com/api/crm/inbound/leads/', data=body, method='POST', headers={
        'Content-Type': 'application/json', 'X-CRM-Key': os.environ['CRM_KEY'], 'X-CRM-Timestamp': stamp,
        'X-CRM-Nonce': nonce, 'X-CRM-Signature': sign, 'Idempotency-Key': submission_id})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status in (200, 201)
    except urllib.error.HTTPError:
        return False
```

Node.js:

```js
import { createHmac, randomBytes } from 'node:crypto';

export async function sendLead(lead, submissionId) {
  const body = JSON.stringify(lead);
  const stamp = String(Math.floor(Date.now() / 1000));
  const nonce = randomBytes(16).toString('hex');
  const sign = createHmac('sha256', process.env.CRM_SECRET).update(`${stamp}.${nonce}.${body}`).digest('hex');
  const response = await fetch('https://trackme.signtechlimited.com/api/crm/inbound/leads/', {
    method: 'POST', body,
    headers: { 'Content-Type': 'application/json', 'X-CRM-Key': process.env.CRM_KEY, 'X-CRM-Timestamp': stamp,
               'X-CRM-Nonce': nonce, 'X-CRM-Signature': sign, 'Idempotency-Key': submissionId },
  });
  return response.ok;
}
```

Hidden robot field for your form:

```html
<input type="text" name="website_url" tabindex="-1" autocomplete="off" aria-hidden="true" style="position:absolute;left:-9999px">
```

## 6. Browser requests

Cross-origin requests are answered only for the three sites above (`CRM_INBOUND_ORIGINS`). This does not
replace the signature. The limit counts per website key
and visitor address; behind one proxy on the same network the address is found without extra settings.
