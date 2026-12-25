from stakeout_perception.chat.stats import WindowMessage
from stakeout_perception.chat.windows import ClosedWindow, WindowAccumulator


def at(t: float, text: str = "hi", author: str = "a") -> WindowMessage:
    return WindowMessage(t, author, text)


def starts(closed: list[ClosedWindow]) -> list[tuple[int, bool]]:
    return [(w.window_start, w.chat_available) for w in closed]


def test_a_window_closes_fifteen_seconds_after_its_end() -> None:
    acc = WindowAccumulator(start_at=0.0)
    acc.add(at(3))
    assert acc.close_ready(24.9) == []
    [window] = acc.close_ready(25.0)
    assert (window.window_start, window.window_end) == (0, 10)
    assert window.chat_available
    assert window.stats.message_count == 1


def test_windows_sit_on_a_ten_second_grid_and_come_out_in_order() -> None:
    acc = WindowAccumulator(start_at=0.0)
    acc.add(at(10))
    acc.add(at(9.99))
    acc.add(at(25))
    closed = acc.close_ready(60)
    assert [(w.window_start, w.stats.message_count) for w in closed] == [
        (0, 1),
        (10, 1),
        (20, 1),
        (30, 0),
    ]


def test_a_quiet_connected_window_is_zero_messages_and_available() -> None:
    acc = WindowAccumulator(start_at=0.0)
    [window] = acc.close_ready(25)
    assert window.chat_available
    assert window.stats.message_count == 0


def test_a_message_for_a_closed_window_is_dropped_and_counted_late() -> None:
    acc = WindowAccumulator(start_at=0.0)
    acc.close_ready(25)
    acc.add(at(4))
    acc.add(at(5))
    assert acc.take_late() == 2
    assert acc.take_late() == 0
    assert acc.close_ready(35)[0].stats.message_count == 0


def test_a_window_that_overlaps_an_outage_is_unavailable() -> None:
    acc = WindowAccumulator(start_at=0.0)
    acc.set_available(False, at=12)
    acc.set_available(True, at=31)
    assert starts(acc.close_ready(70)) == [
        (0, True),
        (10, False),
        (20, False),
        (30, False),
        (40, True),
    ]


def test_an_outage_with_no_end_stays_unavailable() -> None:
    acc = WindowAccumulator(start_at=0.0)
    acc.set_available(False, at=0)
    assert starts(acc.close_ready(45)) == [(0, False), (10, False), (20, False)]


def test_a_restart_marks_the_gap_and_its_partial_window_unavailable() -> None:
    acc = WindowAccumulator(start_at=47.0, last_closed_end=20)
    assert starts(acc.close_ready(100)) == [
        (20, False),
        (30, False),
        (40, False),
        (50, True),
        (60, True),
        (70, True),
    ]


def test_a_restart_on_the_grid_has_no_partial_window() -> None:
    acc = WindowAccumulator(start_at=50.0, last_closed_end=30)
    assert starts(acc.close_ready(75)) == [(30, False), (40, False), (50, True)]


def test_a_first_start_mid_window_marks_only_that_partial_window() -> None:
    acc = WindowAccumulator(start_at=47.0)
    assert starts(acc.close_ready(75)) == [(40, False), (50, True)]


def test_messages_from_the_partial_window_do_not_make_it_available() -> None:
    acc = WindowAccumulator(start_at=47.0, last_closed_end=40)
    acc.add(at(45))
    acc.add(at(55))
    [partial, full] = acc.close_ready(75)
    assert not partial.chat_available
    assert full.stats.message_count == 1
    assert acc.take_late() == 0
