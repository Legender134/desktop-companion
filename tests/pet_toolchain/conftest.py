from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


@pytest.fixture
def short_local_tmp_path() -> Iterator[Path]:
    # Keep the complete path within the Windows budget exercised by the toolchain.
    with TemporaryDirectory(prefix="ptc-") as path:
        yield Path(path)
