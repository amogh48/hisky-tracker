"""Shows everything found in one check as one Windows notification."""

import time
from datetime import datetime
from pathlib import Path

from .alerts import Alert
from .source import URL

# Windows cuts off long notifications. The full list always goes in the log.
MAX_LINES = 3
CONFIRM_SECONDS = 5


class NotificationError(Exception):
    """Windows didn't show the notification."""


def build_message(alerts: list[Alert], test: bool = False) -> tuple[str, str, str]:
    """The title, main text and small print for one notification."""
    if alerts[0].kind == "failures":
        title = "HiSky checks are failing"
        small_print = "This does not mean there are no flights"
    elif alerts[0].kind == "stopped":
        title = "HiSky check didn't finish"
        small_print = "You may miss fare alerts until this is fixed"
    elif alerts[0].kind == "missing":
        title = "HiSky flights are missing"
        small_print = "If you booked one of them, check it on HiSky"
    elif alerts[0].kind == "warning":
        title = "HiSky tracker problem"
        small_print = "The fare check itself worked"
    else:
        count = sum(alert.kind not in ("missing", "warning") for alert in alerts)
        updates = "1 fare update" if count == 1 else f"{count} fare updates"
        title = f"HiSky: {updates}"
        small_print = "Calendar price. Confirm on HiSky before booking"
    if test:
        title = f"TEST - {title}"

    lines = [alert.text for alert in alerts[:MAX_LINES]]
    # Use the room that's left to explain the main news. A list of dates is too long.
    if len(lines) < MAX_LINES and alerts[0].detail and alerts[0].kind != "new_dates":
        lines.insert(1, alerts[0].detail)
    if len(alerts) > MAX_LINES:
        # No "+N more": the notification centre may show only the first line.
        small_print = f"All {len(alerts)} are in alerts.log. {small_print}"
    return title, "\n".join(lines), small_print


def show(title: str, text: str, small_print: str) -> None:
    """Show a notification, and return only once Windows confirms it has it."""
    try:
        from windows_toasts import NotificationSetting, Toast, WindowsToaster

        toaster = WindowsToaster("HiSky fare tracker")
        setting = toaster.notification_setting
        # None means Windows hasn't seen a notification from this program yet.
        if setting not in (None, NotificationSetting.Enabled):
            raise NotificationError(
                f"notifications are turned off in Windows Settings ({setting.name})"
            )
        toast = Toast([title, text], attribution_text=small_print, launch_action=URL)
        toaster.show_toast(toast)
        # Windows shows it in the background, so make sure it really arrived.
        give_up = time.monotonic() + CONFIRM_SECONDS
        while toast.tag not in {t.tag for t in toaster.get_action_center_toasts()}:
            if time.monotonic() > give_up:
                raise NotificationError("Windows accepted it but it never appeared")
            time.sleep(0.1)
    except NotificationError:
        raise
    except Exception as error:  # Windows can refuse in many different ways
        raise NotificationError(f"{type(error).__name__}: {error}") from error


def write_log(
    path: Path, checked_at: datetime, alerts: list[Alert], problem: str | None
) -> None:
    """Add the full list of alerts to a text file you can open in Notepad."""
    lines = [f"{checked_at.astimezone():%Y-%m-%d %H:%M}"]
    if problem:
        lines[0] += f"  NOT SHOWN: {problem}"
    for alert in alerts:
        lines.append(f"  - {alert.text}")
        if alert.detail:
            lines.append(f"    {alert.detail}")
    with path.open("a", encoding="utf-8") as log:
        log.write("\n".join(lines) + "\n")
