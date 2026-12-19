# China (CN) region — known limitation (issue #138)

**Status: not supported yet.** Selecting *China* in the config flow always ends
in `Invalid email or password` / `Ayla auth failed: 404` — the credentials are
valid, the account simply lives in a different Ayla tenant.

## What happens

1. Gigya login (`accounts.eu1.gigya.com`) succeeds: Gigya is global.
2. The integration then calls `POST https://user-field.ayla.com.cn/api/v1/token_sign_in`
   with the **US** application pair (`DeLonghiCoffeeIdKit-yA-id` / its secret).
3. Ayla China is a separate tenant: it does not know that application and replies
   `404 {"errors":"Could not find application"}`.

The config flow turns that 404 into `invalid_auth` ("Invalid email or password"),
which is misleading: the password was never checked, the application lookup failed first.

### Evidence (probed 2026-12-18)

| Endpoint | App pair | HTTP |
|---|---|---|
| `user-field-eu.aylanetworks.com` | EU | 406 (app found, token rejected) |
| `user-field-eu.aylanetworks.com` | US | 404 Could not find application |
| `user-field.ayla.com.cn` | EU | 404 Could not find application |
| `user-field.ayla.com.cn` | US | 404 Could not find application |
| `user-field.ayla.com.cn` | CN (as configured) | 404 Could not find application |

With a deliberately invalid token, EU↔EU answers 406 (app found) and any pair
aimed at `*.ayla.com.cn` answers 404 — the application lookup happens before the
token/password is checked. The CN pair currently configured in `const.py`
(`DeLonghiCoffeeIdKit-yA-id`) is therefore not registered in the CN tenant either.

## What would fix it

The CN app pair shipped inside the WeChat mini program **德龙 Coffee Link**
(app-id / app-secret), or telemetry from a CN machine showing the real pair.
They are not published anywhere we could find (GitHub code search, public
repos `actabi/delonghi_coffeelink`, `aioecam`, `PyDeLonghiAPI`, `cremalink`,
web search): every Ayla CN mention is only the endpoint host, never a pair.
Guessing an app-id is not acceptable — it would break silently and prove nothing.

## What to do meanwhile

- The integration cannot log in to a China-region account: keep the machine on
  the WeChat mini program, or use the LAN/local path if your machine exposes it.
- If you own an ECAM450.86.T CN and can capture the mini program's
  `token_sign_in` request (app_id, app_secret) or give us a CN test account,
  please comment on issue #138 — that is the only blocker.
