"""stadiacast.input_protocol: the compressed form of an input series, and what a series of gamepad
messages says: each message once, and the controls it does not name where they were."""

from __future__ import annotations

import gzip
import time
import zlib

import pytest

from stadiacast import input_protocol
from stadiacast.input_protocol import MAX_SERIES_BYTES, InputDecoder, decompress_series
from stadiacast.protos import Protos


def raw_deflate(data: bytes) -> bytes:
    deflater = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return deflater.compress(data) + deflater.flush()


@pytest.mark.parametrize("compress", [gzip.compress, zlib.compress, raw_deflate], ids=["gzip", "zlib", "raw deflate"])
def test_a_series_decompresses_in_each_framing(compress):
    assert decompress_series(compress(b"series" * 50)) == b"series" * 50
    assert decompress_series(compress(b"x" * MAX_SERIES_BYTES)) == b"x" * MAX_SERIES_BYTES


@pytest.mark.parametrize("compress", [gzip.compress, zlib.compress, raw_deflate], ids=["gzip", "zlib", "raw deflate"])
def test_a_series_that_expands_beyond_the_limit_is_refused_without_inflating_it(compress):
    bomb = compress(b"\0" * (64 * 1024 * 1024))  # 64 MiB in about 64 KiB
    started = time.perf_counter()
    with pytest.raises(ValueError, match="expands beyond"):
        decompress_series(bomb)
    assert time.perf_counter() - started < 0.5
    with pytest.raises(ValueError, match="expands beyond"):
        decompress_series(compress(b"x" * (MAX_SERIES_BYTES + 1)))


@pytest.mark.parametrize("data", [b"", b"not compressed", gzip.compress(b"series" * 50)[:-6], zlib.compress(b"s")[:-2]])
def test_what_is_not_a_whole_compressed_stream_is_a_value_error(data):
    with pytest.raises(ValueError, match="neither zlib/gzip nor raw deflate"):
        decompress_series(data)


def test_the_decoder_reads_a_compressed_series_and_refuses_an_oversized_one():
    protos = Protos()
    series = protos.InputMessageSeries()
    series.session_id, series.sequence_number = "seven", 3
    plain = series.SerializeToString()
    msg = protos.InputProtocolMessage()
    msg.compressed_series, msg.uncompressed_size = gzip.compress(plain), len(plain)
    out = InputDecoder(protos).decode(msg.SerializeToString())
    assert (out["compressed"], out["session_id"], out["sequence_number"]) == (True, "seven", 3)
    msg.compressed_series = gzip.compress(b"\0" * (MAX_SERIES_BYTES + 1))
    with pytest.raises(ValueError, match="expands beyond"):
        InputDecoder(protos).decode(msg.SerializeToString())


def series(protos: Protos, sequence: int, messages: list[tuple[int, dict[str, int]]], session: str = "s") -> bytes:
    """An ``InputProtocolMessage`` whose series holds one ``GamepadMessage_V2`` for gamepad 1 per
    entry of ``messages``: its time in microseconds, and the fields it names."""
    s = protos.InputMessageSeries()
    s.session_id, s.sequence_number = session, sequence
    s.base_timestamp_us = min(at for at, _ in messages)
    for at, fields in messages:
        slim = s.messages.add()
        slim.relative_time_us = at - s.base_timestamp_us
        slim.gamepad_message_v2.id = 1
        for name, value in fields.items():
            setattr(slim.gamepad_message_v2, name, value)
    msg = protos.InputProtocolMessage()
    msg.input_message_series.CopyFrom(s)
    return msg.SerializeToString()


def test_a_gamepad_message_names_what_changed_and_the_rest_stands() -> None:
    """A stick that is held does not come again with every button: a message that names the
    buttons alone leaves the stick where the message before it put it."""
    protos = Protos()
    dec = InputDecoder(protos)
    (ev,) = dec.decode(series(protos, 1, [(1000, {"axis_left_x": 20000, "trigger_right": 255})]))["events"]
    assert (ev["buttons"], ev["axes"]["lx"], ev["axes"]["rt"]) == ("0x00000000", 20000, 255)
    (ev,) = dec.decode(series(protos, 2, [(9000, {"buttons": 0x1000})]))["events"]
    assert ev["pressed"] == [12] and ev["axes_changed"] == []
    assert ev["axes"] == {"lx": 20000, "ly": 0, "rx": 0, "ry": 0, "lt": 0, "rt": 255}
    (ev,) = dec.decode(series(protos, 3, [(17000, {"axis_left_y": -5})]))["events"]
    assert ev["buttons"] == "0x00001000" and ev["pressed"] == ev["released"] == []
    assert (ev["axes"]["lx"], ev["axes"]["ly"], ev["axes_changed"]) == (20000, -5, ["ly"])
    # a field that is named with nothing in it is the control back at rest
    (ev,) = dec.decode(series(protos, 4, [(25000, {"axis_left_x": 0, "buttons": 0})]))["events"]
    assert ev["released"] == [12] and ev["axes"]["lx"] == 0 and ev["axes"]["rt"] == 255


def test_a_gamepad_message_that_names_no_control_is_no_report() -> None:
    """A message can say who is there and nothing of what is held. Read as a report it would be a
    pad at rest, and let go of whatever the reports before it held."""
    protos = Protos()
    dec = InputDecoder(protos)
    dec.decode(series(protos, 1, [(1000, {"axis_left_y": -5, "trigger_right": 255, "buttons": 0x1000})]))
    (ev,) = dec.decode(series(protos, 2, [(9000, {"device_presence": True, "device_type": 2})]))["events"]
    assert ev == {
        "t_us": 9000,
        "relative_time_us": 0,
        "type": "gamepad",
        "version": 2,
        "id": 1,
        "device_presence": True,
        "device_type": "TYPE_YETI",
    }
    # and the controls are where they were for the next message that names one
    (ev,) = dec.decode(series(protos, 3, [(17000, {"axis_left_x": 3})]))["events"]
    assert ev["buttons"] == "0x00001000" and ev["pressed"] == ev["released"] == []
    assert ev["axes"] == {"lx": 3, "ly": -5, "rx": 0, "ry": 0, "lt": 0, "rt": 255}
    # a message that names a control at rest is a report: of a control at rest
    (ev,) = dec.decode(series(protos, 4, [(25000, {"buttons": 0})]))["events"]
    assert ev["released"] == [12] and ev["axes"]["rt"] == 255


def test_a_message_that_a_later_series_repeats_is_read_once() -> None:
    """A series carries the messages the display has not acknowledged yet, so the same message
    comes in several. Read again, the stick of an older message would take back a newer one's."""
    protos = Protos()
    events: list[dict] = []
    dec = InputDecoder(protos, on_event=events.append)
    first, second, third = (1000, {"axis_left_x": 100}), (9000, {"axis_left_x": 200}), (17000, {"buttons": 0x2000})
    out = dec.decode(series(protos, 1, [first]))
    assert (len(out["events"]), out.get("repeated", 0), out["n_messages"]) == (1, 0, 1)
    out = dec.decode(series(protos, 2, [first, second]))
    assert (len(out["events"]), out["repeated"]) == (1, 1) and out["events"][0]["axes"]["lx"] == 200
    out = dec.decode(series(protos, 3, [first, second, third]))
    assert (len(out["events"]), out["repeated"]) == (1, 2)
    assert out["events"][0]["pressed"] == [13] and out["events"][0]["axes"]["lx"] == 200
    # a datagram that arrives late holds nothing new
    out = dec.decode(series(protos, 2, [first, second]))
    assert (out["events"], out["repeated"]) == ([], 2)
    assert [ev["axes"]["lx"] for ev in events] == [100, 200, 200] and dec.stats["repeated"] == 5
    assert dec.stats["gamepad"] == 3 and dec.stats["messages"] == 4


def test_a_message_is_known_by_its_time_and_content_not_by_being_older() -> None:
    """The times follow the display's clock, and a clock that is corrected can go back. A decoder
    that took everything older than the newest for a repeat would then read nothing until the
    clock had caught up."""
    protos = Protos()
    dec = InputDecoder(protos)
    dec.decode(series(protos, 1, [(5_000_000, {"axis_left_x": 100})]))
    # the clock has gone back two seconds: a new message, older than the newest by its time
    out = dec.decode(series(protos, 2, [(5_000_000, {"axis_left_x": 100}), (3_000_000, {"axis_left_x": 200})]))
    assert out["repeated"] == 1 and [ev["axes"]["lx"] for ev in out["events"]] == [200]
    # two messages of one time are two messages when they say different things
    out = dec.decode(series(protos, 3, [(3_000_000, {"axis_left_x": 200}), (3_000_000, {"axis_left_x": 300})]))
    assert out["repeated"] == 1 and [ev["axes"]["lx"] for ev in out["events"]] == [300]
    # the same words at another time are another message
    out = dec.decode(series(protos, 4, [(3_008_000, {"axis_left_x": 300})]))
    assert out.get("repeated", 0) == 0 and out["events"][0]["axes_changed"] == []
    # and in another session of the input protocol
    out = dec.decode(series(protos, 1, [(3_008_000, {"axis_left_x": 300})], session="another"))
    assert out.get("repeated", 0) == 0 and len(out["events"]) == 1


def test_messages_of_every_kind_are_read_once() -> None:
    protos = Protos()
    dec = InputDecoder(protos)
    msg = protos.InputProtocolMessage()
    s = msg.input_message_series
    s.sequence_number, s.base_timestamp_us = 1, 1000
    s.messages.add().keyboard_message_v2.SetInParent()
    old = s.messages.add().gamepad_message
    old.button.id, old.button.buttons = 4, 0x10
    s.messages.add()  # a message with nothing in it
    out = dec.decode(msg.SerializeToString())
    assert [ev["type"] for ev in out["events"]] == ["keyboard_message_v2", "gamepad", "empty"]
    assert out["events"][1]["pressed"] == [4]
    s.sequence_number = 2
    last = s.messages.add()
    last.relative_time_us = 8000
    last.gamepad_message.button.id, last.gamepad_message.button.buttons = 4, 0
    out = dec.decode(msg.SerializeToString())
    assert out["repeated"] == 3 and [ev["released"] for ev in out["events"]] == [[4]]


def test_the_decoder_remembers_a_bounded_number_of_messages(monkeypatch) -> None:
    monkeypatch.setattr(input_protocol, "MESSAGES_REMEMBERED", 3)
    protos = Protos()
    dec = InputDecoder(protos)
    sent = [(1000 * n, {"axis_left_x": n}) for n in range(1, 6)]
    for n, message in enumerate(sent, 1):
        dec.decode(series(protos, n, [message]))
    out = dec.decode(series(protos, 6, sent[3:]))  # the newest are known
    assert (out["events"], out["repeated"]) == ([], 2)
    out = dec.decode(series(protos, 7, sent[:1]))  # the oldest is forgotten: read as a new one
    assert [ev["axes"]["lx"] for ev in out["events"]] == [1] and len(dec._read) == 3


def test_a_decoder_that_is_reset_reads_the_next_message_against_a_pad_at_rest() -> None:
    protos = Protos()
    dec = InputDecoder(protos)
    held = series(protos, 1, [(50_000, {"axis_left_x": 20000, "buttons": 0x1000})])
    dec.decode(held)
    dec.reset()
    # the next game session builds on nothing
    (ev,) = dec.decode(series(protos, 1, [(1000, {"axis_right_x": 7})], session="next"))["events"]
    assert ev["buttons"] == "0x00000000" and ev["axes"]["lx"] == 0 and ev["axes"]["rx"] == 7
    # and a message it was sent before is one it has not read
    (ev,) = dec.decode(held)["events"]
    assert ev["pressed"] == [12] and ev["axes"]["lx"] == 20000
