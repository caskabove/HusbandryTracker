# Smart Temp/Humidity Sensor Shopper's Guide

*A quick guide to picking the right sensor setup before you buy — for anyone new to smart temp/humidity sensors.*

---

## First, a heads-up: "Tuya" isn't a brand, it's a backend

You'll see "Tuya" everywhere on these listings, but it's not one company selling one product line — it's a **cloud platform that hundreds of different brands build their devices on top of**. That matters for two reasons:

1. **A device can be "Tuya-powered" and still not be Tuya-compatible in the way you'd expect.** Some brands white-label the Tuya backend but lock their device to their *own* app and account — you can't just add it inside the generic Tuya Smart app, even though the underlying tech is the same. Watch for this: if a listing has its own named app in the instructions (not "Tuya Smart" or "Smart Life"), assume you'll need to create a separate account with that brand, with its own login and password, even if it's Tuya under the hood.
2. **Ecosystem compatibility is really about the app/account, not the radio protocol.** Two "Zigbee 3.0" devices from different brands can still fail to talk to each other if their apps/clouds don't match (see the Aqara note below).

## What Husbandry Tracker reads automatically today

- **Govee sensors** (H5074, H5102): recommended. Found over Bluetooth with no accounts or keys.
- **TP-Link Kasa and Tapo plugs**: recommended. Found on your own Wi-Fi with no accounts or keys.
  (Support is new and not yet tested on real hardware.)
- **Gosund and other Tuya Wi-Fi plugs**: supported **for people who already own them**, but **not
  recommended for new purchases**. See [Why we don't recommend Tuya
  devices](#why-we-dont-recommend-tuya-devices) below.

## What's not automatic yet

- **Tuya-app temp/humidity sensors** (Wi-Fi or Zigbee): not read automatically yet; log them as
  Manual Sensors. Automatic support is planned, but it will have the same key problem as Tuya
  plugs (below), so we don't recommend buying them for Husbandry Tracker. If you already own one, it
  works fine as a Manual Sensor.

**Practical effect while you're buying today:** buy **Govee** sensors and **Kasa/Tapo** plugs.
They connect with zero manual logging and no extra accounts, starting now.

---

## Why we don't recommend Tuya devices

Tuya devices (including Gosund, and most plugs and sensors set up in the **Smart Life** or **Tuya
Smart** apps) work fine in their own app. The trouble is getting Husbandry Tracker to talk to them
directly:

- **Each device needs a secret "local key", and only Tuya's cloud has it.** Nothing on your
  network gives it out, and the Smart Life app won't show it to you.
- **Tuya's official way to get keys is a developer account with a time-limited trial.** It's free
  for about a month, and you can expect to renew it only once. After that, there's no
  Tuya-supported way to add a plug, even though it still works in the Smart Life app.
- **The other way is a community tool that Tuya could break at any time.** It signs in with your
  Smart Life app by QR code, but it borrows Home Assistant's registration with Tuya to do it.
- **Device IDs and keys change when you re-pair.** Remove a plug from Smart Life and add it again, or factory-reset
  it, and it gets a new device ID and key. Once the trial is used up, you may not be able to add
  it back at all.

**Already own Tuya plugs?** Keep using them. Once a plug is added, Husbandry Tracker talks to it
directly over your Wi-Fi and never needs Tuya's cloud again. [How To: Add a Gosund Smart
Plug](HOWTO_ADD_GOSUND_PLUG.md#3-get-each-plugs-device-id-and-local-key) explains both ways to get
the keys. Write them down somewhere safe once you have them.

## Smart plugs: what to buy

**Buy TP-Link Kasa or Tapo.** Husbandry Tracker finds them on your Wi-Fi by itself: no developer
account, no keys to copy, no trial that runs out. See [How To: Add a Kasa or Tapo
Plug](HOWTO_ADD_KASA_TAPO_PLUG.md).

- **Want to see power use** (watts, to catch a dead bulb or heat mat)? Pick a model with an energy
  meter, for example Kasa **KP115** or **EP25**, or Tapo **P110** or **P115**.
- **On/off only is fine?** Basic models like Kasa **EP10** or Tapo **P100** are cheaper.
- **Several outlets in one strip?** Kasa **HS300** (each outlet reports its own power use).

---

## Before you shop: answer these 4 questions

### 1. Which ecosystem does it actually run on — and do you care about automatic readings *now* or are you OK waiting?

- Want it hands-off starting **today**? → **Govee** (sensors) and **Kasa/Tapo** (plugs).
- OK hand-logging, in exchange for more sensor/brand choice? → any sensor works as a Manual
  Sensor. Tuya-app sensors are cheap and plentiful, but see [Why we don't recommend Tuya
  devices](#why-we-dont-recommend-tuya-devices) before counting on them going automatic.
- Considering some other named brand? → If its app is its own separate branded app (see the
  account/password section below), it's likely never automatic unless Husbandry Tracker builds a
  dedicated plugin for that specific brand.

### 2. Will you be adding more animals/sensors down the road?

This decides whether a Zigbee gateway is worth the extra money (this applies within the Tuya-app world specifically — Govee, Kasa and Tapo don't use gateways).

- **Just one animal, no plans to expand →** a WiFi-direct sensor alone is usually the better deal.
- **Multiple enclosures now, or planning to grow →** a Zigbee gateway starts to make sense, because **one gateway supports unlimited Zigbee sensors** added one at a time, usually cheaper per sensor than buying WiFi versions repeatedly.

**Rule of thumb:** 3+ sensors eventually → the gateway usually pays for itself. 1–2 → skip it.

### 3. Do you need to *control* something, or just *monitor* it?

- **Monitor-only sensors** — just report readings to your phone (and to Husbandry Tracker, automatically or by hand depending on brand — see above).
- **Plug/relay controllers** — a smart outlet that can turn a heat mat, humidifier, or fan on/off. For Husbandry Tracker, buy Kasa or Tapo (see [Smart plugs: what to buy](#smart-plugs-what-to-buy)).

**If you already have a thermostat** (like a Zoo Med ReptiTemp) controlling your heat source, you likely just want a **monitor-only** sensor.

**If you want the app to actually switch equipment on/off**, look for "controller"/"relay"/"switch" in the listing.

### 4. Do you want a screen on the device itself, or phone-only?

Doesn't affect compatibility — just personal preference for glancing at the tank vs. always checking the app.

---

## WiFi vs. Zigbee (within the Tuya-app world)

| | **WiFi-direct** | **Zigbee + Gateway** |
|---|---|---|
| **Upfront cost (1 sensor)** | ~$10–20, nothing else needed | ~$35–45 (gateway + first sensor) |
| **Cost per additional sensor** | Full price each time (~$10–20) | Cheaper per sensor after the gateway (~$8–20) |
| **Setup steps** | Connect once, done | Set up gateway once, then pair each sensor to it |
| **Best for** | 1–2 sensors, simple setup | 3+ sensors, growing collection |
| **Uses your WiFi** | Yes, every sensor | No, only the gateway does |
| **Extra point of failure** | None | Yes — gateway drops, everything on it drops |
| **2.4GHz-only requirement** | Yes, the sensor | Yes, but only the gateway — sensors don't care |

---

## What is NOT compatible — and why

### ❌ Zoo Med smart devices
There aren't any. Zoo Med's ReptiTemp thermostats/gauges are standalone digital/analog devices — no app, no cloud, nothing to connect. Not a compatibility gap, just nothing to connect to.

### ❌ REPTI ZOO "Smart WIFI" line
Looks Tuya-compatible, isn't. Runs on its own separate proprietary cloud/app, not Tuya's — won't show up in Tuya Smart no matter how you try to add it. Treat it as a fully separate ecosystem.

### ⚠️ Any device with its own named brand app (not "Tuya Smart"/"Smart Life")
This is the "branded account" trap. Some devices are Tuya-powered underneath but require you to sign up for *that brand's own account* — with its own password — to use the device at all. That account boundary means Husbandry Tracker can't reach the device's data without a plugin built specifically for that brand, even if it's technically running on Tuya's infrastructure. Practically: if setup asks you to create an account under a brand name you don't recognize (not Tuya, not Govee, not Gosund), assume it's its own island for now.

### ❌ Mixing hub brands (Zigbee specifically)
A Zigbee sensor only pairs with a Tuya gateway if it's a **Tuya-protocol** Zigbee device. **Aqara**, for example, makes Zigbee 3.0 sensors that need *Aqara's own* hub — "Zigbee 3.0" on the box doesn't guarantee cross-brand compatibility. When buying a Zigbee sensor for a Tuya gateway, confirm the listing says "Tuya" or "Smart Life app," not just "Zigbee 3.0."

### ❌ 5GHz WiFi
Neither WiFi-direct sensors nor Tuya gateways can join a 5GHz network — only 2.4GHz. If your router broadcasts one combined network name, you may need to temporarily split the bands during setup.

---

## FAQ: Does the gateway (or my computer) need to stay on all the time?

**The gateway: yes, always on.** It's the *only* path a Zigbee sensor has to reach WiFi or the internet at all — if it loses power, every sensor connected to it goes dark immediately, even inside the Tuya app itself, completely separate from Husbandry Tracker. Treat it like your router or modem: plug it in somewhere you never unplug.

**Your Husbandry Tracker computer: no — gateway or not.** This is independent of whether you have a gateway at all:
- **Today (Manual Sensor logging):** it only needs to be on at the moment you sit down to type in a reading. Off the rest of the time, no data is "missed" — you're just choosing when to transcribe.
- **Once automatic plugin support ships:** it would only need to be on when it checks in to pull fresh data. The cloud (Tuya's, Govee's, whichever) holds the history in between, so your computer being off overnight wouldn't lose readings — it'd just catch up next time it's on.

**So the two "always on" requirements don't transfer to each other.** Having a gateway doesn't make your computer need to run 24/7, and *not* having a gateway (WiFi-direct sensors) doesn't add any always-on burden either — your computer's schedule is the same either way. The gateway's always-on rule exists purely because it's the sensor's only lifeline to the outside world, which is a Zigbee-specific quirk, not a general "smart sensor" rule.

---

## Quick picks

- **"I want automatic readings in Husbandry Tracker starting today, simplest option"** → Govee sensor (monitoring) or Kasa/Tapo plug (if you need on/off).
- **"I'm OK hand-logging, but want more sensor choice/lower cost"** → any cheap sensor as a Manual Sensor. A Tuya-app WiFi sensor (~$10–15) works, but read [Why we don't recommend Tuya devices](#why-we-dont-recommend-tuya-devices) first.
- **"I have several tanks and plan to add more"** → one Govee sensor per tank.
- **"I want to see or switch my heat mat's plug"** → Kasa or Tapo plug, ideally one with an energy meter.
- **"I already own Gosund or other Tuya plugs"** → Keep them. See [How To: Add a Gosund Smart Plug](HOWTO_ADD_GOSUND_PLUG.md).
- **"I own Zoo Med or REPTI ZOO smart gear already"** → Won't integrate with any of the above. Keep it separate, or replace with Govee sensors and Kasa/Tapo plugs if you want one unified app.
- **"A product's setup wants me to create some other brand's account"** → Treat it as its own island unless/until Husbandry Tracker lists a plugin for that specific brand.
