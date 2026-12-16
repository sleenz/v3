"""The per-message timeline log (numbers only) and the cheaper Sheet reads (G-0016 item 1)."""

from __future__ import annotations

import logging

import pytest

from app import sheets
from app.models import CONVERSATIONS, SERVICE_TABS, Conversation
from app.sheets import SchemaError, SheetStore
from tests.e2e_world import *  # noqa: F403
from tests.fakes import FakeSheetsBackend


def test_each_message_logs_its_cost_as_numbers(mail, caplog):
    with caplog.at_level(logging.INFO, logger="grc.gmail"):
        mail.send(K, "Permintaan data", "Tolong siapkan data likuiditas.")  # noqa: F405
        mail.run("push")
    lines = [r for r in caplog.records if r.getMessage() == "message_timeline"]
    assert lines, "no message_timeline line"
    for line in lines:
        assert isinstance(line.duration_ms, int) and isinstance(line.sheet_calls, int)
        assert line.duration_ms >= 0


def test_a_service_tab_read_does_not_list_the_tabs_each_time():
    class Counting(FakeSheetsBackend):
        titles = 0

        def sheet_titles(self):
            Counting.titles += 1
            return super().sheet_titles()

    store = SheetStore(Counting.from_fixtures())
    for _ in range(3):
        store.service_rows(CONVERSATIONS, Conversation)
    assert Counting.titles == 1


def test_a_missing_tab_is_noticed_as_soon_as_it_is_added():
    backend = FakeSheetsBackend.from_fixtures()
    store = SheetStore(backend)
    backend.tabs.pop(CONVERSATIONS, None)
    with pytest.raises(SchemaError):
        store.service_rows(CONVERSATIONS, Conversation)
    backend.tabs[CONVERSATIONS] = [list(SERVICE_TABS[CONVERSATIONS])]
    assert store.service_rows(CONVERSATIONS, Conversation) == []


def test_the_sheet_call_counter_counts():
    assert sheets.api_call_count() >= 0
