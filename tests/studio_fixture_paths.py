"""Canonical temporary paths for synthetic Studio fixtures."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from library_manager import studio_people


# Windows CI may spell the temp parent with an 8.3 alias. Configure fixtures
# beneath the long path so they pass the same alias checks as any other root.
STUDIO_TEMP_ROOT = Path(tempfile.gettempdir()).resolve(strict=True)
PEOPLE_FIXTURE_AREA = STUDIO_TEMP_ROOT / "studio_people_phase1"


@contextmanager
def people_fixture_environment(environment: Mapping[str, str]) -> Iterator[None]:
    settings = {**environment, "STUDIO_PEOPLE_FIXTURE_AREA": str(PEOPLE_FIXTURE_AREA)}
    # In-process tests have already imported the module. Subprocesses read the
    # same synthetic area from their environment on import.
    with (
        patch.object(studio_people, "FIXTURE_AREA", PEOPLE_FIXTURE_AREA),
        patch.dict(os.environ, settings),
    ):
        yield
