# Tuya keys come from an imported Key File; no Tuya developer account

**Status**: accepted (RHA-81). Supersedes ADR 0030's cloud Discover.

Tuya plugs need a device ID and local key. Until now those came from a Tuya IoT developer project
(Access ID/Secret, `tinytuya.Cloud`). Its free IoT Core trial can in practice be renewed only once,
after which no new or re-paired plug could be added. Now, the user runs the community
`tuya-local-key` tool themselves (QR login with the Smart Life / Tuya Smart app), exports its CSV
(a **Key File**), and imports it on the Tuya Plugin's Settings Page. The developer account is
removed completely: settings, saved secrets (deleted by migration), `web/tuya_discover.py`, and
every cloud Discover button. Nothing in Husbandry Tracker calls Tuya's cloud any more.

**Considered Options**

- *Build the QR login into the app* (`tuya-device-sharing-sdk`): rejected. The only working
  client registration is Home Assistant's, so users would be asked to authorize "Home Assistant"
  inside a paid CaskAbove product, and Tuya or HA could revoke it at any time. We chose not to ask
  Tuya for our own registration.
- *Keep the developer account as a fallback*: rejected for simplicity. The trade-off is accepted:
  if the community tool breaks, nobody can add a *new* Tuya plug until it's fixed. Plugs already
  added keep working, since polling is LAN-only.
- *Have the app start and stop the tool via Docker*: rejected, as it amounts to operating
  third-party software from our app and owning its support. The Settings Page gives guided steps
  instead.

**Consequences**

- Import creates or updates **Known Devices** only, never Plugs. It takes plug categories only
  (`cz` socket, `pc` power strip, `kg` switch) and lists what it skipped. A power strip is one
  Known Device, registered through Add Plug Group. Re-importing updates a changed key on the Known
  Device *and* on any Plug registered with that device ID. It adds new devices, never deletes
  missing ones, and never overwrites a user-given name. The Key File's `ip` column is the
  account's public IP and is ignored. The file is parsed in memory and never stored. Admins only.
- `discover.py` becomes a LAN-only check: a broadcast scan matched against imported keys, with a
  status call per found device to confirm its key, reporting found, offline, key out of date, and
  "on your network but not in your Key File". IPs aren't pinned.
- Tuya *sensors* in a Key File are skipped. In testing, a battery Wi-Fi T&H sensor never answered on
  the LAN, so sensor support is separate work.
- Tuya's ADR 0063 warning card is removed. One plain `cannot` line notes the community-tool
  dependency, and the generic `warning` field stays in the Plugin Standard.
