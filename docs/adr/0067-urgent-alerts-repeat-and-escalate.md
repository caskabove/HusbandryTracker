# Urgent Alerts repeat until resolved and escalate to the Admin

**Status**: accepted (amends ADR 0010's "fires exactly once" for Urgent Alerts only)

ADR 0010 fires an Alert once on entering `alerting` and once on `resolved`, to avoid notification
spam. That's still right for ordinary Alerts, but an Urgent Alert (temperature out of range, or a
Heat Source Plug with zero power or unreachable) exists to wake someone. A single buzz at 03:00 is
easy to sleep through, and ntfy gives the app no way to learn that the keeper saw it: the phone
can't report back to an app on the home network. So an Urgent Alert is re-sent every 10 minutes, up
to 3 more times (about 30 minutes in total), and stops as soon as the condition resolves. If an
Urgent Alert about a Keeper's Enclosure is still unresolved after the last repeat, it is also sent
to the Admin's Alert Topic, unless the Admin already receives it (as a co-owner of the Room, or
through "every Alert").

**Considered Options**: fire once (a missed buzz means nobody knows), and repeat indefinitely (risks
the keeper turning urgent Alerts off altogether). A real acknowledgement ("I'm on it" stops the
repeats) would need the phone to reach the app, which is out of reach until the remote-access
relay (RHA-6) exists. The relay would be a natural place to add it later.

**Implementation notes (RHA-136)**: repeats run from Ingest's loop (`alerts.repeat_urgent_alerts`),
timed from each Alert's `last_sent_at`; escalation goes out one interval after the third repeat.
An ordinary Alert that becomes urgent while open (humidity first, then temperature too) is sent
again as urgent and starts the repeats. Checked against ntfy's docs at the time: the Android app
subscribes from an `ntfy://host/topic` link (so the Account page's QR code holds one), and breaking
through Do Not Disturb is a per-priority notification setting the user turns on in the ntfy app,
not a permission it requests; the docs don't cover iPhone deep links or how iOS treats priority 5,
so the page offers one-tap copy of the topic for iPhone and its wording stays general. Existing
Plugs got Heat Source from the same guess new ones get; the release notes ask keepers to check.
