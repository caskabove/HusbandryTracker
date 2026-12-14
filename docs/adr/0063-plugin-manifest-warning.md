# A Plugin manifest `warning` for limits that can strand a user

**Status**: accepted (RHA-81)

**Context**: Tuya/Gosund plugs need a device ID and local key that only Tuya's cloud hands out,
through a developer project's free IoT Core trial. In practice that trial can be renewed only once.
After that, there's no Tuya-supported way to add a plug: it still works in the Smart Life app, but
Husbandry Tracker can't get its keys. Re-pairing or factory-resetting a plug gives it a new device
ID and key, so a plug that has to be re-paired after the trial is gone can't be added back. The
only workaround is a community QR-login tool that borrows Home Assistant's Tuya registration (see
RHA-81). We decided not to build that into the app or recommend Tuya devices.

The Plugin Settings page (ADR 0061) already lists limits under **It can't**, but that list mixes
everyday limits ("can't see schedules saved in Smart Life") with this one, which can leave a user
with hardware they can't use. It sits below **How it works** and is easy to skim past.

**Decision**: the Plugin Standard's manifest gains an optional top-level `warning`:
`{"title": str (≤100), "points": [str, ...]}`. When present:

- the Plugin's Settings page shows it as a red-edged card (`role="alert"`) directly under the
  heading card, before **How it works**;
- the Admin Plugins card shows the title as a red link to that card under the Plugin's
  description.

It's for limits that can strand a user or their purchase. Ordinary limits stay in `cannot`.
`tuya_lan` is the first user: its warning says the trial can likely be renewed only once, that new
or re-paired plugs can't be added once it's gone, to save every key while the trial is active, that
the community tool may work but isn't supported, and to buy Kasa/Tapo instead.

**Consequences**: `schemas/plugin_manifest.schema.json` allows `warning`; `web/plugin_catalog.py`
carries it on `PluginInfo`; `admin_plugin.html`, `admin_app.html` and `style.css` render it;
`docs/plugin-standard.md` documents it. `tuya_lan` goes to 1.2.0. The how-tos, User Guide and
Shopper's Guide now say to expect a single renewal, and that re-pairing changes the device ID too.
