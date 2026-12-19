"""Startup copy of existing wallet disputes must not stop the process."""

from unittest.mock import AsyncMock, patch

import pytest

from acn import api as api_module


@pytest.mark.asyncio
async def test_startup_copy_failure_is_logged_and_startup_continues() -> None:
    service = AsyncMock()
    service.copy_existing_disputes.side_effect = RuntimeError("copy failed")

    with patch.object(api_module.logger, "error") as logged:
        await api_module._copy_existing_wallet_disputes(service)

    service.copy_existing_disputes.assert_awaited_once()
    logged.assert_called()
    assert logged.call_args.args[0] == "wallet_dispute_copy_failed"
    assert logged.call_args.kwargs["error"] == "copy failed"
