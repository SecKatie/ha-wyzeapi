"""Tests for the Wyze Home Monitoring alarm panel."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.components.alarm_control_panel import AlarmControlPanelState as State
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
import pytest
from wyzeapy.exceptions import AccessTokenError, RefreshTokenError
from wyzeapy.services.hms_service import HMSMode

from custom_components.wyzeapi.alarm_control_panel import WyzeHomeMonitoring

EMPTY_REPLY = TypeError("'NoneType' object is not subscriptable")


def _panel() -> tuple[WyzeHomeMonitoring, SimpleNamespace]:
    service = SimpleNamespace(hms_id="hms", update=AsyncMock(), set_mode=AsyncMock())
    return WyzeHomeMonitoring(service), service


async def _poll(panel, service, reply) -> State | None:
    service.update.side_effect = [reply]
    await panel.async_update()
    return panel.alarm_state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "mode", "shown", "confirmed"),
    [
        ("arm_home", HMSMode.HOME, State.ARMING, State.ARMED_HOME),
        ("arm_away", HMSMode.AWAY, State.ARMING, State.ARMED_AWAY),
        ("disarm", HMSMode.DISARMED, State.DISARMED, State.DISARMED),
    ],
)
async def test_actions_need_no_code(action, mode, shown, confirmed) -> None:
    panel, service = _panel()
    # The handler Home Assistant calls, which enforces the code requirement.
    await getattr(panel, f"async_handle_alarm_{action}")()
    service.set_mode.assert_awaited_once_with(mode)
    assert panel.alarm_state is shown

    # The update right after the action doesn't ask Wyze; the next one does.
    await panel.async_update()
    service.update.assert_not_awaited()
    assert await _poll(panel, service, mode) is confirmed


@pytest.mark.asyncio
async def test_changing() -> None:
    panel, service = _panel()
    assert panel.alarm_state is None
    assert await _poll(panel, service, HMSMode.DISARMED) is State.DISARMED
    assert await _poll(panel, service, HMSMode.CHANGING) is State.ARMING
    assert await _poll(panel, service, HMSMode.AWAY) is State.ARMED_AWAY
    # An armed system is never shown as disarmed while it changes.
    assert await _poll(panel, service, HMSMode.CHANGING) is State.ARMED_AWAY


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [EMPTY_REPLY, AccessTokenError(), TimeoutError()])
async def test_failed_updates(error) -> None:
    panel, service = _panel()
    await _poll(panel, service, HMSMode.HOME)
    for available in (True, True, False):
        assert await _poll(panel, service, error) is State.ARMED_HOME
        assert panel.available is available
    assert await _poll(panel, service, HMSMode.HOME) is State.ARMED_HOME
    assert panel.available


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [EMPTY_REPLY, AccessTokenError(), TimeoutError()])
async def test_failed_action_is_reported(error) -> None:
    panel, service = _panel()
    await _poll(panel, service, HMSMode.AWAY)
    service.set_mode.side_effect = error
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await panel.async_alarm_disarm()
    assert panel.alarm_state is State.ARMED_AWAY


@pytest.mark.asyncio
async def test_rejected_login_starts_reauth() -> None:
    panel, service = _panel()
    with pytest.raises(ConfigEntryAuthFailed):
        await _poll(panel, service, RefreshTokenError())
