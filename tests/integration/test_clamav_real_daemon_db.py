"""Optional integration test against a real ClamAV daemon (pinned: clamav/clamav:1.4).

Set CLAMD_TEST_HOST (and optionally CLAMD_TEST_PORT=3310) when a real clamd
container/daemon is running. Skips explicitly when no live daemon is configured.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

from app.services.malware_scanner import ClamAVScanner, ScanOutcome

EICAR_TEST_STRING = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


@pytest.mark.asyncio
async def test_real_clamav_daemon_clean_and_eicar() -> None:
    """Verify real clamd INSTREAM interoperability when CLAMD_TEST_HOST is configured."""
    host = os.environ.get("CLAMD_TEST_HOST")
    if not host:
        pytest.skip("CLAMD_TEST_HOST not set; real ClamAV daemon unavailable in this environment.")

    port = int(os.environ.get("CLAMD_TEST_PORT", "3310"))
    scanner = ClamAVScanner(host=host, port=port, timeout_seconds=10.0)

    async def _clean_stream() -> AsyncIterator[bytes]:
        yield b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

    async def _eicar_stream() -> AsyncIterator[bytes]:
        yield EICAR_TEST_STRING

    res_clean = await scanner.scan_stream(_clean_stream(), max_bytes=1024 * 1024)
    assert res_clean.outcome == ScanOutcome.CLEAN

    res_eicar = await scanner.scan_stream(_eicar_stream(), max_bytes=1024 * 1024)
    assert res_eicar.outcome == ScanOutcome.INFECTED
    assert res_eicar.signature is not None
