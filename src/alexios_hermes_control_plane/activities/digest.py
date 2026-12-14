from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services import digest
from alexios_hermes_control_plane.services.telegram import TelegramClient


@activity.defn
async def send_daily_digest(request: dict[str, Any]) -> dict[str, Any]:
    """Compose the daily digest from the ledger and send it once per UTC day per chat.

    request: {"day": "YYYY-MM-DD" (UTC), "workflow_id": str | None}. Disabled or unconfigured
    Telegram returns status DISABLED without reading or sending anything."""
    settings = get_settings()
    day = str(request["day"])
    workflow_id = request.get("workflow_id")
    client = TelegramClient(settings.telegram_bot_token or "")
    try:
        return await digest.deliver(
            settings, day, client.send_message, str(workflow_id) if workflow_id else None
        )
    except digest.DigestDeliveryError as exc:
        # The message names chat ids, status codes and exception types only (no bot URL).
        raise ApplicationError(f"daily digest not delivered: {exc}") from None
