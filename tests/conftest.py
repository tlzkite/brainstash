# SPDX-License-Identifier: GPL-3.0-or-later
import pytest


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own data file, home folder, and no color, so real data is never touched."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BRAINSTASH_DB", str(tmp_path / "tasks.db"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)


@pytest.fixture
def frozen(monkeypatch):
    """Pin the store's clock to noon on a fixed day, so a run that crosses midnight cannot fail."""
    from datetime import datetime

    from brainstash import db as dbmod
    moment = datetime(2026, 6, 15, 12, 0, 0)
    monkeypatch.setattr(dbmod, "clock", lambda: moment)
    return moment
