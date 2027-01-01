# SPDX-License-Identifier: Apache-2.0
"""Global pytest isolation fixture preventing in-process os.environ / PATH mutations from leaking across tests."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from src import rust_core


@pytest.fixture(autouse=True)
def _isolate_process_environ_and_rust_cache() -> Iterator[None]:
    snapshot = os.environ.copy()
    rust_core.clear_rust_core_cache()
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(snapshot)
        rust_core.clear_rust_core_cache()
