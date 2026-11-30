import pytest
import asyncio
from unittest.mock import AsyncMock, patch, MagicMock
from llm_gateway.licensing.manager import (
    start_licensing,
    stop_licensing,
    licencia_checkin_loop,
)

@pytest.mark.asyncio
async def test_licensing_lifecycle_startup_and_shutdown():
    with patch("llm_gateway.licensing.manager.get_licencia_client") as mock_get_client:
        mock_client = AsyncMock()
        mock_get_client.return_value = mock_client

        # Startup
        await start_licensing()
        mock_client.validate.assert_called_once()

        # Shutdown
        await stop_licensing()
        mock_client.deactivate.assert_called_once()

@pytest.mark.asyncio
async def test_licencia_checkin_loop_interval():
    with patch("llm_gateway.licensing.manager.get_licencia_client") as mock_get_client:
        mock_client = AsyncMock()
        # No server-provided interval yet, so the loop argument (1h) decides.
        mock_client.check_in_interval_hours = None
        mock_get_client.return_value = mock_client

        # Run loop for a split second with mock sleep
        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_sleep.side_effect = [None, asyncio.CancelledError]
            try:
                await licencia_checkin_loop(interval_hours=1)
            except asyncio.CancelledError:
                pass

            assert mock_client.validate.call_count >= 1
            assert mock_sleep.call_args_list[0].args[0] == 1 * 3600


@pytest.mark.asyncio
async def test_licencia_checkin_loop_prefers_server_check_in_interval():
    """The interval reported by the licensing server wins over the startup argument."""
    with patch("llm_gateway.licensing.manager.get_licencia_client") as mock_get_client:
        mock_client = AsyncMock()
        mock_client.check_in_interval_hours = 3
        mock_get_client.return_value = mock_client

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_sleep.side_effect = [None, asyncio.CancelledError]
            try:
                await licencia_checkin_loop(interval_hours=6)
            except asyncio.CancelledError:
                pass

            assert mock_client.validate.call_count >= 1
            # 3h straight from the server, not the 6h startup default
            assert mock_sleep.call_args_list[0].args[0] == 3 * 3600


@pytest.mark.asyncio
async def test_licencia_checkin_loop_picks_up_interval_update_from_server():
    """A new checkInInterval learned during a check-in applies to the next sleep."""
    with patch("llm_gateway.licensing.manager.get_licencia_client") as mock_get_client:
        mock_client = AsyncMock()
        mock_client.check_in_interval_hours = 3

        async def _validate_updates_interval():
            mock_client.check_in_interval_hours = 12

        mock_client.validate = AsyncMock(side_effect=_validate_updates_interval)
        mock_get_client.return_value = mock_client

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            mock_sleep.side_effect = [None, asyncio.CancelledError]
            try:
                await licencia_checkin_loop(interval_hours=6)
            except asyncio.CancelledError:
                pass

            assert mock_sleep.call_args_list[0].args[0] == 3 * 3600
            assert mock_sleep.call_args_list[1].args[0] == 12 * 3600
