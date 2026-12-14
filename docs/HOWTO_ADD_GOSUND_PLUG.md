# How To: Add a Gosund (Tuya) Smart Plug

This covers Gosund and other Tuya Wi-Fi smart plugs and power strips: the kind you plug a heat mat,
basking bulb, fan, or light into so Husbandry Tracker can see whether it's on or off,
automatically. These plugs run on Tuya's technology and are set up in the **Smart Life** or
**Tuya Smart** app.

> **Shopping for new plugs?** We recommend TP-Link **Kasa** or **Tapo**: Husbandry Tracker finds
> them on your Wi-Fi with no setup step at all (see [How To: Add a Kasa or Tapo
> Plug](HOWTO_ADD_KASA_TAPO_PLUG.md)). If you already have Tuya plugs, they work well too. They just
> need the one-time setup step in this guide.

**Read this first:** Husbandry Tracker talks to each plug directly over your Wi-Fi, using the plug's
**device ID** and **local key** (think of them as its name and password). Tuya keeps those in its
cloud, so you get them once with a free community tool: you sign in with your phone app, and it
exports a **Key File** listing every device on your account. Import that file into Husbandry
Tracker and all your plugs are ready to add. After that, Husbandry Tracker never needs Tuya's cloud.

**Contents**
1. [What You Need](#1-what-you-need)
2. [Pair the Plug in Smart Life](#2-pair-the-plug-in-smart-life)
3. [Get Your Key File and Import It](#3-get-your-key-file-and-import-it)
4. [Add Each Plug](#4-add-each-plug)
5. [Check the On/Off Switch Key (Power Strips)](#5-check-the-onoff-switch-key-power-strips)
6. [If You Re-pair or Reset a Plug](#6-if-you-re-pair-or-reset-a-plug)
7. [Using It Day to Day](#7-using-it-day-to-day)

---

## 1. What You Need

- **The plug itself**, plugged into power.
- **The Smart Life or Tuya Smart app** on your phone, free from your phone's app store. **Not
  Google Home**: it can control the same plug, but it has no way to hand Husbandry Tracker the keys
  it needs.
- **Your phone connected to 2.4GHz Wi-Fi during pairing.** Most inexpensive smart plugs can only
  join a 2.4GHz network, not 5GHz. If your router broadcasts both under the same name, this is the
  most common reason pairing silently fails (see the same callout in the [Tuya Zigbee sensor
  how-to](HOWTO_TUYA_TEMP_HUMIDITY_PROBE_SENSOR.md#1-what-you-need) for how to check).
- **Docker Desktop** on this computer, free, to run the key tool in step 3. The plugin page links to
  it.

---

## 2. Pair the Plug in Smart Life

1. Open the **Smart Life** (or Tuya Smart) app and create a free account if you haven't already.
2. Tap **Add Device**. Select the plug (often under "Electrical" → "Socket"), or let it
   auto-detect nearby.
3. Follow the on-screen pairing steps. This is where the 2.4GHz Wi-Fi matters: you'll be asked for
   your Wi-Fi password so the plug can join your network directly.
4. Give it a name in the app. Husbandry Tracker uses that name as a starting point, and you can
   change it later.
5. Confirm you can turn it on/off from the app before moving on.

Already have plugs working in the app? Skip to step 3.

---

## 3. Get Your Key File and Import It

In Husbandry Tracker, go to **Admin → Plugins** and click **Settings** next to **Tuya / Gosund Smart
Plugs**. If it says **Inactive**, click **Activate**. The **Devices** section walks you through
these steps, with a **Copy** button for each command:

1. **Install Docker Desktop** and start it (skip this if you already have it).
2. **Start the key tool.** Open a Command Prompt and run the command shown on the page. It starts
   [tuya-local-key](https://github.com/vineetchoudhary/tuya-local-key), a free, open-source community
   tool (not made by us or by Tuya), visible only to this computer.
3. **Open the tool** at [http://localhost:8000](http://localhost:8000).
4. **Enter your User Code.** In the app on your phone: **Me** → **Settings** (gear icon) →
   **Account and Security** → **User Code**. Type it into the tool's page.
5. **Scan the QR code on your computer screen.** In the app, tap **+** → **Scan**, point your
   phone at the screen, and confirm. The plugs themselves don't need a QR code: every device on your
   account is listed. If the app says you're authorizing **"Home Assistant"**, that's expected. The
   tool signs in through Tuya's registration for Home Assistant, a popular smart-home app. It does
   **not** connect your plugs to Home Assistant.
6. **Export the CSV** from the tool's page. That file is your **Key File**.
7. **Import it**: choose the file in the upload box on the plugin page and click **Import Key File**.
   You'll see a summary, for example *"Imported 14 plugs and 3 power strips. Skipped 1: T & H
   Sensor (Tuya sensors aren't read automatically yet; add it as a Manual Sensor)."*
8. **Clean up.** Click **Log out** on the tool's page, then run the cleanup command shown on the
   plugin page to remove the tool.

**Your Key File contains your device keys.** Delete it from your Downloads folder afterwards, or
keep it somewhere private (a password manager works well). Husbandry Tracker keeps its own copy of
each key, so you don't need the file again unless you re-pair a plug.

**Check your plugs (optional).** Click **Check my plugs on this network** on the same page. After
about 20 seconds it lists each imported plug as *found, key works*, *not found* (unplugged or
offline), or *key out of date*. It also lists any Tuya device on your network that isn't in your
Key File, which means it was added to Smart Life after your export.

---

## 4. Add Each Plug

Plugs are added from **Admin** (`/admin/app`), in the **Add Plug** card.

1. Set **Tracking Mode** to **Smart** and **Plug type** to **Tuya / Gosund**.
2. In **Named devices**, pick the plug. That fills in its **device ID** and **local key** for you,
   and uses its name as the label if the label is still empty.
3. Give it a **Purpose** (heat, light, cooling, ...).
4. Leave **Outlet / DPS key** as `1` for a single-outlet plug. Leave **LAN IP** blank: Husbandry
   Tracker finds the plug by itself. Only fill it in if a plug keeps failing to connect.
5. **Belongs to:** check the Enclosure(s) it serves (almost always just one), or pick a Room for a
   room-wide fixture.
6. Click **Create**. Within a few seconds the plug shows its on/off state. Turn it on or off in the
   phone app to check that Husbandry Tracker follows.

**Power strips** are added with **Add Plug Group** instead: pick the strip in its **Named devices**
list, and it creates every outlet at once, sharing the strip's one device ID and key (see the User
Guide's [Plug Groups section](USER_GUIDE.md#8-grouping-outlets-on-a-power-strip-plug-groups)).

---

## 5. Check the On/Off Switch Key (Power Strips)

Single-outlet plugs almost always use `1`, so there's nothing to check. On a power strip, each
outlet has its own number (commonly `1`, `2`, `3`, and `7` for the USB port). If turning an outlet on
in Husbandry Tracker switches the wrong one, open that Plug's **Edit** page and click **Probe**: it
shows everything the strip reports, so you can toggle the outlet in the phone app and watch which
number flips. Put that number in **Outlet / DPS key**.

---

## 6. If You Re-pair or Reset a Plug

Removing a plug from Smart Life and pairing it again, or factory-resetting it, gives it a new local
key (and sometimes a new device ID). Husbandry Tracker will lose contact with it until you:

1. Run the key tool again and export a fresh Key File (step 3).
2. Import it on the plugin page. Husbandry Tracker updates the key everywhere it's used, including
   any Plug already set up with that device, and says which ones it updated. Names you've given
   devices are never overwritten, and nothing is deleted.

If the plug got a new **device ID**, it shows up as a new named device instead. Open the old Plug's
**Edit** page, pick the new device in **Named devices**, and save: its history is kept.

---

## 7. Using It Day to Day

Nothing to do: Husbandry Tracker polls each plug directly over your Wi-Fi every few seconds and
updates its on/off status automatically, with no app or internet needed. The **Command** buttons on
its pill (dashboard, Room, or Enclosure page) turn it on/off right from Husbandry Tracker, which is
useful for reacting quickly to an alert. The **Schedules** card shows its inferred on-time once
Husbandry Tracker has watched it through at least one full on/off cycle. Until then it says "no
schedule data yet", which is expected, not an error.
