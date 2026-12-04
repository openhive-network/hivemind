import os
from datetime import UTC, datetime
from typing import Final

import hive._version as generated

VERSION: Final[str] = generated.__version__


def _git_date(stamped: str | None) -> datetime:
    if not stamped:
        return datetime.fromisoformat(generated.__git_revision_date__)
    date = datetime.fromisoformat(stamped)
    # _version.py's date is naive UTC.
    return date.astimezone(UTC).replace(tzinfo=None) if date.tzinfo else date


# An AIDEV-published image is reused unchanged for every commit that leaves its inputs alone, so its
# _version.py may name an earlier commit (or none); the publish stamps the commit it publishes into these.
GIT_REVISION: Final[str] = os.environ.get('HIVEMIND_GIT_REVISION') or generated.__git_revision__
GIT_DATE: Final[datetime] = _git_date(os.environ.get('HIVEMIND_GIT_DATE'))
