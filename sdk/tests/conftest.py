import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def no_long_wait(monkeypatch):
    """A hub that is away is tried again for 5 minutes; tests that need this set it themselves."""
    import scrape_hub_client
    monkeypatch.setattr(scrape_hub_client._Auth, "HUB_WAIT_S", 0)
