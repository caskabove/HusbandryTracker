# How To: Add a Gosund Smart Plug

This covers Gosund WiFi smart plugs — the kind you plug a heat mat, basking bulb, fan, or light
into so Husbandry Tracker can see whether it's on or off, automatically. These plugs run on Tuya's
technology under the hood (same company behind the Tuya Smart app), but are set up through a
different, older app: **Smart Life**.

> **Not recommended for new purchases.** This guide is for plugs you **already own**. If you're
> still shopping, buy TP-Link **Kasa** or **Tapo** plugs instead: Husbandry Tracker finds them on
> your Wi-Fi with no extra accounts (see [How To: Add a Kasa or Tapo
> Plug](HOWTO_ADD_KASA_TAPO_PLUG.md) and the [Shopper's Guide](Smart_Sensor_Shoppers_Guide.md#smart-plugs-what-to-buy)).
> Gosund and other Tuya plugs keep their **device ID** and **local key** in Tuya's cloud, and Tuya
> gives no simple, permanent way to get them out. Every way of getting them, described in step 3,
> relies on either a time-limited Tuya developer trial or a community tool that Tuya could break at
> any time.

**Read this first:** unlike the Govee sensor or the Tuya Zigbee sensor, this device connects
directly to your home WiFi — no Bluetooth, no gateway/hub needed. Getting Husbandry Tracker talking to
it needs one extra step beyond just pairing it in the app: getting each plug's device ID and local
key out of Tuya's cloud (see [Get Each Plug's Device ID and Local
Key](#3-get-each-plugs-device-id-and-local-key) below). Once a plug is added, Husbandry Tracker
talks to it directly over your Wi-Fi and never needs Tuya's cloud again.

**Keep a copy of your keys.** Write each plug's device ID and local key down somewhere safe (a
password manager works well). If you ever reinstall Husbandry Tracker, you can type them back in
without fetching them again. A plug's device ID and key only change if you remove it from Smart
Life and pair it again, or factory-reset it. **Avoid doing that**: once the Tuya trial is used up,
you may not be able to add that plug back.

**Contents**
1. [What You Need](#1-what-you-need)
2. [Add Tuya Device (Pairing the Plug in Smart Life)](#2-add-tuya-device-pairing-the-plug-in-smart-life)
3. [Get Each Plug's Device ID and Local Key](#3-get-each-plugs-device-id-and-local-key)
4. [Confirming the On/Off Switch Key](#4-confirming-the-onoff-switch-key)
5. [Adding It to Husbandry Tracker](#5-adding-it-to-husbandry-tracker)
6. [Using It Day to Day](#6-using-it-day-to-day)

---

## 1. What You Need

- **The Gosund plug itself**, plugged into power.
- **The Smart Life app** on your phone — free, from your phone's app store (search "Smart Life").
  **Not Google Home** — Google Home has no way to hand Husbandry Tracker the credentials it needs, even
  though it can also control the same plug. Gosund plugs must be set up in Smart Life (or Tuya
  Smart — either works for this step) for the rest of this guide to work.
- **Your phone connected to 2.4GHz WiFi during pairing** — most inexpensive smart plugs, this one
  included, can only join a 2.4GHz network, not 5GHz. If your router broadcasts both under the same
  name, this is the most common reason pairing silently fails — see the same callout in the [Tuya
  Zigbee sensor how-to](HOWTO_TUYA_TEMP_HUMIDITY_PROBE_SENSOR.md#1-what-you-need) for how to check.
- **One of the two ways to get your plugs' keys** in step 3: a community QR-login tool (no Tuya
  account to create), or a free Tuya IoT developer account (its free plan is a trial that runs
  out).

---

## 2. Add Tuya Device (Pairing the Plug in Smart Life)

1. Open the **Smart Life** app and create a free account if you haven't already.
2. Tap **Add Device**. Scroll down through the categories/device list and select the plug (often
   listed under "Electrical" → "Socket," or it may auto-detect nearby).
3. Follow the on-screen pairing steps — this is where your phone's 2.4GHz WiFi connection matters
   (see the callout above); you'll be asked for your WiFi password so the plug itself can join your
   network directly.
4. Give it a name in the app — this is just for your own reference in Smart Life, separate from
   whatever label you give it in Husbandry Tracker later.
5. Confirm you can turn it on/off from the app before moving on.

*(If any of these exact screens or button names don't match what you actually see, let me know — this
section is written from how Tuya's standard pairing flow normally works, not a verified run-through,
and I'd rather fix it than leave it wrong.)*

---

## 3. Get Each Plug's Device ID and Local Key

Every Gosund plug has a **device ID** and **local key** — think of them like a name and password
Husbandry Tracker needs to talk to the plug directly over your WiFi, without going through Tuya's cloud
every time. Unlike a Govee sensor's ID, these can't be found with a simple scan. They live only in
Tuya's cloud, tied to the Smart Life account you paired the plug with. There are two ways to get
them. Pick one:

| | **Option A: QR-login tool** | **Option B: Tuya developer account** |
|---|---|---|
| Tuya account to create | None, you sign in with your Smart Life app | A Tuya IoT developer account and Cloud project |
| Runs out? | No trial, but it's a community tool Tuya could break | Yes, free trial of about a month; expect to renew it only once |
| Filling in the Add Plug form | Copy and paste the ID and key yourself | **Discover Devices** button fills them in |
| What you install | Docker Desktop or Python | Nothing |

### Option A: QR-login tool (no Tuya developer account)

[tuya-local-key](https://github.com/vineetchoudhary/tuya-local-key) is a free, open-source
community tool (not part of Husbandry Tracker, and not made by Tuya). It shows a QR code **on your
computer screen**, you scan that with the Smart Life app on your phone to sign in, and it lists
every device on your Smart Life account with its device ID and local key. **The plugs themselves
don't need a QR code**: any plug that shows up in your Smart Life app will be listed. You only need it once, to copy the keys. After that you can log it out and delete it:
your plugs and the Smart Life app keep working as before.

**Know before you use it:**
- When you confirm the login, Smart Life may say you're authorizing **"Home Assistant"**. That's
  expected: the tool signs in through Tuya's registration for Home Assistant, a popular smart-home
  app. It does **not** connect your plugs to Home Assistant.
- Because it borrows that registration, Tuya could stop it working at any time. If it does, use
  Option B.
- While it's running, anyone who can open its page can see your keys. Use the command below
  exactly as written: the `127.0.0.1` part keeps the page visible to this computer only.

**Steps (with Docker Desktop):**

1. Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) and start it.
2. Open a Command Prompt and run:
   ```
   docker run -d --name tuya-local-key -p 127.0.0.1:8000:8000 -v tuya-session:/data ghcr.io/vineetchoudhary/tuya-local-key:latest
   ```
3. Open [http://localhost:8000](http://localhost:8000) in your browser.
4. In the Smart Life app, find your **User Code**: **Me** → **Settings** (gear icon) → **Account
   and Security** → **User Code**. Type it into the page.
5. The page shows a QR code on your computer screen. In Smart Life on your phone, tap **+** →
   **Scan**, point the camera at the screen, and confirm the login.
   (If the code expires, start again. If scanning fails, see the tool's README for the Tuya Smart
   fallback.)
6. Your devices are listed. Click each plug and copy its **device ID** and **local key** into your
   safe place (see "Keep a copy of your keys" above). Keys are hidden on screen but can still be
   copied.
7. When you're done, click **Log out** on the page, then remove the tool:
   ```
   docker rm -f tuya-local-key
   docker volume rm tuya-session
   ```

If you'd rather not install Docker, the tool can also run from Python. See its
[README](https://github.com/vineetchoudhary/tuya-local-key#readme).

Then go to [step 4](#4-confirming-the-onoff-switch-key) and [step
5](#5-adding-it-to-husbandry-tracker), pasting the ID and key into the Add Plug form's **Tuya
device_id** and **Tuya local_key** fields instead of clicking Discover Devices.

### Option B: Tuya developer account

This links a free Tuya developer account to the same account you used in Smart Life. The linking
happens entirely on Tuya's own website. It's a one-time setup, not something you repeat per plug,
**but its free plan is a trial that runs out** (see [The free trial runs
out](#the-free-trial-runs-out)).

1. Go to [iot.tuya.com](https://iot.tuya.com) and create a free account if you don't already have
   one.
2. Create a "Cloud" project, then link it to your Smart Life account — this step usually involves
   scanning a QR code with your phone (in the Smart Life app) to prove it's really your account.
3. The project's page shows an **Access ID** and **Access Secret**. In Husbandry Tracker, go to the
   Admin page's **Plugins** card, click **Settings** next to **Tuya / Gosund Smart Plugs**, and
   under **Settings** paste both in, pick your API Region (Americas,
   Europe, China, or India — matching where your Tuya Cloud project was created), and click **Save**.

**This step's website screens belong to Tuya, not Husbandry Tracker** — their exact wording/layout can
change over time and isn't something this guide can promise pixel-for-pixel. If you get stuck partway
through, tell me exactly what screen/prompt you're on and I'll help from there.

Once saved, every Add Plug and Add Plug Group form gets a **Discover Devices** button: click it, and
Husbandry Tracker asks Tuya's cloud for every device linked to that account, listing each by name —
click the one you mean and it fills in the device ID and local key for you. No Command Prompt, no
`devices.json` file to protect — the Access Secret is saved once, server-side, and is never shown
again once you've entered it.

### The free trial runs out

> **Heads-up: Tuya's free plan is a time-limited trial.** Getting a plug's device ID and local
> key depends on the **IoT Core** service in your Tuya project. It's free, but only as a trial of
> about a month. Tuya lets you extend it from **Cloud → Cloud Services → IoT Core → Extend Trial
> Period**, but **expect to be able to renew it only once.** After that, Tuya refuses to list your
> devices until you pay, and **Discover Devices** says "IoT Core service subscription has expired."
>
> **What stops working, and what doesn't.** Plugs you've already added **keep working** after the
> trial ends. Husbandry Tracker talks to them directly over your Wi-Fi with the key it already
> saved, and never asks the cloud. What stops working is adding a *new* plug, or re-adding one you
> removed from Smart Life and paired again, or factory-reset (that gives it a new device ID and
> local key). Your plugs still work in the Smart Life app; Husbandry Tracker just can't get their
> keys.
>
> **So: while the trial is active, scan and name every plug you own,** including ones you're not
> using yet. Go to Admin → Plugins → **Settings** next to Tuya / Gosund Smart Plugs → **Devices**,
> click the scan button, and give each plug a name. Husbandry Tracker saves each plug's key when
> you name it, so you can add those plugs any time later, with no cloud needed.
>
> **Trial already over?** [Option A](#option-a-qr-login-tool-no-tuya-developer-account) may
> still work, since it doesn't use the trial, but it's a community tool Tuya could stop at any
> time. If it doesn't work for you, there's currently no other way to add new Tuya plugs.

---

## 4. Confirming the On/Off Switch Key

The Discover Devices button already fills in a **best guess** at the on/off switch key (most
single-outlet plugs use "1"), but it's a guess, not a guarantee — some models use a different DPS
layout. Worth a quick check before trusting it, using a small script that (unlike Discover) does
need a one-time Python install: [Python itself](https://www.python.org/downloads/) (check "Add
python.exe to PATH" during install) plus a download or `git clone` of the [Husbandry Tracker
repository](https://github.com/caskabove/HusbandryTracker) — anywhere on your computer, just to
borrow its `tools/` folder and `requirements.txt`. Then, in a Command Prompt in that folder:

```
pip install -r requirements.txt
python tools\tuya_probe.py <device_id> <local_key> --ip <ip_from_discover>
```

While this is running, toggle the plug from the Smart Life app and confirm which key flips in the
output. If it's not what Discover filled in, enter the correct number instead in the next step. If
it matches, this whole step is skippable.

Leave the IP address blank later in Husbandry Tracker unless a plug keeps failing to connect.

---

## 5. Adding It to Husbandry Tracker

Unlike Sensors (added from the Enclosure/Room they belong to), Plugs are added from Husbandry Tracker's
**main Admin page** (`/admin`), in its own **"Plugs"** card.

1. Fill out the **"Add Plug"** form: **Tracking Mode: Smart**, a label (e.g. "UTH", "basking bulb"),
   and a **Purpose** (heat/light/cooling/etc.).
2. **Belongs to**: check the Enclosure(s) it serves (almost always just one — check more than one
   only if a single physical plug controls several tubs at once), or pick a Room instead for a
   genuinely room-wide fixture.
3. Click **Discover Devices**, then click this plug from the list — that fills in the **device ID**
   and **local key** (and takes a best guess at Outlet/DPS key — see step 4 above) for you. If you
   used Option A in step 3, paste the device ID and local key into those fields yourself instead.
4. Double-check **Outlet/DPS key** is `1` (or whatever step 4 above confirmed) unless this is a
   multi-outlet power strip (which needs one row here per outlet actually in use — `2`, `3`, or `7`
   for a USB port — all sharing the same device ID/local key).
5. Click **Create**.

---

## 6. Using It Day to Day

Nothing to do — Husbandry Tracker polls this plug directly over your WiFi every few seconds and updates
its on/off status automatically, no app needed. The **Command** buttons on its pill (dashboard,
Room, or Enclosure page) let you turn it on/off manually right from Husbandry Tracker — useful for reacting
quickly to an alert. The **Schedules** card shows its inferred on-time once Husbandry Tracker has watched
it through at least one full on/off cycle; until then it'll say "no schedule data yet," which is
expected, not an error.
