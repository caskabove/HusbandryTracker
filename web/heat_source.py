"""Heat Source (see CONTEXT.md: Heat Source; ADR 0067; RHA-136): a yes/no on a Plug marking that it
powers heat. It decides which Plug failures are Urgent Alerts. The box is pre-ticked from a guess
(a Purpose that reads like heat, or a Thermostat-Controlled Plug) and the keeper corrects it; the
box, not the Purpose, is what counts.

HEAT_SOURCE_PATTERN is also handed to the Add Plug form's script (web/static/app.js), so the page
and the server guess the same way.
"""
from __future__ import annotations

import re

# Whole words, case ignored: "heat", "heater", "heat mat", "basking lamp", "CHE", "UTH", "RHP",
# "DHP", "heat tape", "radiant panel", "halogen", "ceramic", "heat cable".
HEAT_SOURCE_PATTERN = (r"\b(heat\w*|bask\w*|che|ceramic|uth|mat|tape|cable|panel|rhp|dhp|radiant|halogen|"
                       r"incandescent|infrared|thermostat)\b")
_HEAT = re.compile(HEAT_SOURCE_PATTERN, re.IGNORECASE)


def guess_heat_source(purpose: str | None, controller_kind: str | None = None) -> bool:
    return controller_kind == "thermostat" or bool(_HEAT.search(purpose or ""))
