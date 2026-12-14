# Status Reports are emailed through the keeper's own SMTP account

**Status**: accepted

Status Reports (scheduled email snapshots, at most three a day per keeper; separate from Alerts,
which stay on ntfy per ADR 0010) are sent over SMTP through a mail account the install's Admin
supplies once for the whole install: server, port, username and an app password, with presets for
common providers and a "Send test email" button. Each keeper then chooses only their recipients,
schedule and Report Format. This keeps the app local-only, with no sending infrastructure for
CaskAbove to run or pay for, and report contents only ever pass through the keeper's own mail
provider.

**Considered Options**:
- **CaskAbove-hosted sending** (through the paid relay, RHA-6): no setup for the keeper, but means
  running mail infrastructure, managing sender reputation, taking on privacy-policy obligations,
  and having every report pass through CaskAbove's servers. Left open as a possible paid add-on
  later, alongside the keeper's own SMTP rather than replacing it.
- **Keeper's own API key for a sending service** (Resend, SendGrid, etc.): as much setup as SMTP,
  plus an extra third party in the path.

**Consequences**: the SMTP password is a stored secret, so it's write-only in the UI and kept out of
backups and exports. Provider sign-in rules are the main risk. Gmail issues an app password only
with 2-Step Verification on, and Microsoft has been retiring password-based SMTP sign-in for
Outlook.com, Hotmail and MSN accounts in favour of OAuth. Check Microsoft's status at
implementation time; Outlook-family users may need a different sending account until OAuth is
supported.
