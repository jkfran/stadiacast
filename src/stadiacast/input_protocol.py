"""The ``InputProtocolMessage`` stream: the controller's input on the game session (and on SRTP).

An ``InputProtocolMessage`` carries either an ``ack_sequence_number`` or an ``InputMessageSeries``
(plain or compressed) of timestamped messages: gamepad state (``GamepadMessage_V2``), keyboard,
mouse, touch and the feedback messages the display sends back.  :class:`InputDecoder` turns a
payload into event dicts with per-gamepad press / release and axis diffs.  The display-link
input report (``ControllerToDisplay`` #3) is a different message, decoded by
:mod:`stadiacast.gamepad`.

Two things make a series more than a list of reports (``docs/protocol.md``, the game session).
Every series holds again the messages the other side has not acknowledged yet, so a message
comes several times.  And a ``GamepadMessage_V2`` names only the controls that changed since the
one before it, so a control it leaves out is where that one left it.
"""

from __future__ import annotations

import zlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from stadiacast.protos import PKG_STREAMING, Protos


def _ignore_event(_ev: dict[str, Any]) -> None:
    """Default ``on_event``."""


#: The most a ``compressed_series`` may expand to.  A series of input messages is a few hundred
#: bytes; the limit keeps a crafted one from filling memory and stalling every controller's link.
MAX_SERIES_BYTES = 64 * 1024


def decompress_series(data: bytes) -> bytes:
    """``InputProtocolMessage.compressed_series``: the firmware mentions both gzip and deflate, so
    try zlib / gzip framing first, then raw deflate."""
    for wbits in (zlib.MAX_WBITS | 32, -zlib.MAX_WBITS):
        inflater = zlib.decompressobj(wbits)
        try:
            series = inflater.decompress(data, MAX_SERIES_BYTES)
            # short of the stream's end, either the limit stopped it or the stream is cut short:
            # asking for one more byte tells which
            beyond = b"" if inflater.eof else inflater.decompress(inflater.unconsumed_tail, 1)
        except zlib.error:
            continue
        if beyond:
            raise ValueError(f"compressed_series expands beyond {MAX_SERIES_BYTES} bytes")
        if inflater.eof:
            return series
    raise ValueError("compressed_series is neither zlib/gzip nor raw deflate")


#: ``GamepadMessage_V2``'s sticks and triggers, under the names the events give them.
V2_AXES = {
    "lx": "axis_left_x",
    "ly": "axis_left_y",
    "rx": "axis_right_x",
    "ry": "axis_right_y",
    "lt": "trigger_left",
    "rt": "trigger_right",
}
#: The fields of a ``GamepadMessage_V2`` that say what is held or moved.  Its other fields say
#: who is there (``device_presence``, ``device_type``, ``registration_info``).
V2_CONTROLS = ("buttons", *V2_AXES.values())
#: How many messages a decoder remembers having read, to know one when a later series holds it
#: again.  A series holds what fits a datagram, far fewer than this.
MESSAGES_REMEMBERED = 8192


@dataclass
class GamepadTracker:
    """Last known state of one gamepad id: what a message that names only the changes builds on,
    and what press / release and axis diffs are taken against."""

    buttons: int = 0
    lx: int = 0
    ly: int = 0
    rx: int = 0
    ry: int = 0
    lt: int = 0
    rt: int = 0
    seen: bool = False


class InputDecoder:
    """Decode ``InputProtocolMessage`` payloads into event dicts.

    Button bit positions are reported raw (``pressed`` / ``released`` lists of bit indices):
    the ``GamepadMessage_V2`` bit layout has not been mapped live, unlike the display-link
    report decoded by :mod:`stadiacast.gamepad`.

    A message is read once: one that an earlier series held already is counted (``repeated``)
    and makes no event.  It is known by its time and its content, not by being older than the
    newest: the times follow the display's clock, and a clock that is corrected can go back.
    A control that a ``GamepadMessage_V2`` does not name stands as it was, and a message that
    names no control at all is no report: its event says who is there and carries no ``axes``.
    :meth:`reset` forgets all of it: a new game session starts from a pad at rest.
    """

    SLIM_FIELDS = (
        "gamepad_message_v2",
        "gamepad_message",
        "keyboard_message_v2",
        "keyboard_message",
        "mouse_message_v2",
        "mouse_message",
        "touch_message_v2",
        "text_input_message_v2",
        "input_future_response_v2",
        "input_feedback_message_v2",
    )

    def __init__(self, protos: Protos, on_event: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.protos = protos
        self.on_event = on_event or _ignore_event
        self.gamepads: dict[int, GamepadTracker] = {}
        self.stats: Counter[str] = Counter()
        # the messages read, oldest first: (series session, time, kind, content)
        self._read: dict[tuple[str, int, str | None, bytes], None] = {}

    def reset(self) -> None:
        """Forget every gamepad's state and every message read: the next message of each gamepad
        is read against a pad at rest."""
        self.gamepads.clear()
        self._read.clear()

    def decode(self, payload: bytes) -> dict[str, Any]:
        """Decode one payload; raises ``DecodeError`` / ``ValueError`` on garbage."""
        msg = self.protos.InputProtocolMessage()
        msg.ParseFromString(payload)
        out: dict[str, Any] = {"events": []}
        if msg.HasField("ack_sequence_number"):
            out["ack_sequence_number"] = msg.ack_sequence_number
        series = None
        if msg.HasField("input_message_series"):
            series = msg.input_message_series
        elif len(msg.compressed_series):
            raw = decompress_series(msg.compressed_series)
            series = self.protos.InputMessageSeries()
            series.ParseFromString(raw)
            out["compressed"] = True
            if msg.HasField("uncompressed_size") and msg.uncompressed_size != len(raw):
                out["uncompressed_size_mismatch"] = [msg.uncompressed_size, len(raw)]
        if series is not None:
            out.update(
                session_id=series.session_id,
                sequence_number=series.sequence_number,
                base_timestamp_us=series.base_timestamp_us,
                n_messages=len(series.messages),
            )
            if series.HasField("ack_time_us"):
                out["ack_time_us"] = series.ack_time_us
            for slim in series.messages:
                ev = self._slim(slim, series)
                if ev is None:  # a message of an earlier series, here again
                    out["repeated"] = out.get("repeated", 0) + 1
                    self.stats["repeated"] += 1
                    continue
                out["events"].append(ev)
                self.stats[ev["type"]] += 1
                self.on_event(ev)
        self.stats["messages"] += 1
        return out

    def _slim(self, slim: Any, series: Any) -> dict[str, Any] | None:
        """One message of a series as an event, or ``None`` for one that was read already."""
        t_us = series.base_timestamp_us + slim.relative_time_us
        name = next((n for n in self.SLIM_FIELDS if slim.HasField(n)), None)
        body = getattr(slim, name) if name is not None else None
        key = (series.session_id, t_us, name, body.SerializeToString() if body is not None else b"")
        if key in self._read:
            return None
        self._read[key] = None
        if len(self._read) > MESSAGES_REMEMBERED:
            del self._read[next(iter(self._read))]
        base = {"t_us": t_us, "relative_time_us": slim.relative_time_us}
        if slim.HasField("rtp_timestamp"):
            base["rtp_timestamp"] = slim.rtp_timestamp
        if slim.HasField("relative_frame_token"):
            base["relative_frame_token"] = slim.relative_frame_token
        if name == "gamepad_message_v2":
            return self._gamepad_v2(body, base)
        if name == "gamepad_message":
            return self._gamepad_v1(body, base)
        ev = dict(base)
        ev["type"] = name or "empty"
        if body is not None:
            ev["data"] = self.to_dict(body)
        return ev

    to_dict = staticmethod(Protos.to_dict)

    def _diff(self, st: GamepadTracker, buttons: int, axes: dict[str, int], ev: dict[str, Any]) -> None:
        changed = (buttons ^ st.buttons) if st.seen else buttons
        ev["pressed"] = [b for b in range(32) if (changed >> b) & 1 and (buttons >> b) & 1]
        ev["released"] = [b for b in range(32) if (changed >> b) & 1 and not (buttons >> b) & 1]
        ev["axes"] = axes
        prev = {"lx": st.lx, "ly": st.ly, "rx": st.rx, "ry": st.ry, "lt": st.lt, "rt": st.rt}
        ev["axes_changed"] = [k for k, v in axes.items() if (not st.seen) or prev.get(k) != v]
        st.buttons, st.seen = buttons, True
        for k, v in axes.items():
            setattr(st, k, v)

    def _gamepad_v2(self, g: Any, base: dict[str, Any]) -> dict[str, Any]:
        ev = dict(base)
        ev.update(type="gamepad", version=2, id=g.id)
        if g.HasField("device_presence"):
            ev["device_presence"] = g.device_presence
        if g.HasField("device_type"):
            ev["device_type"] = self.protos.enum_name(f"{PKG_STREAMING}.GamepadMessage_V2.Type", g.device_type)
        if g.HasField("registration_info"):
            ev["registration_info"] = self.to_dict(g.registration_info)
        if not any(g.HasField(field) for field in V2_CONTROLS):
            return ev  # who is there, not what is held: no report
        st = self.gamepads.setdefault(g.id, GamepadTracker())
        buttons = g.buttons if g.HasField("buttons") else st.buttons
        axes = {name: getattr(g, field) if g.HasField(field) else getattr(st, name) for name, field in V2_AXES.items()}
        ev["buttons"] = f"0x{buttons:08x}"
        self._diff(st, buttons, axes, ev)
        return ev

    def _gamepad_v1(self, g: Any, base: dict[str, Any]) -> dict[str, Any]:
        ev = dict(base)
        ev.update(type="gamepad", version=1)
        if g.HasField("type"):
            ev["message_type"] = self.protos.enum_name(f"{PKG_STREAMING}.GamepadMessageType", g.type)
        gid = None
        for sub in ("register", "button", "joystick", "trigger", "vibration"):
            if g.HasField(sub):
                m = getattr(g, sub)
                ev[sub] = self.to_dict(m)
                gid = m.id if m.HasField("id") else gid
        ev["id"] = gid
        st = self.gamepads.setdefault(gid if gid is not None else -1, GamepadTracker())
        buttons = g.button.buttons if g.HasField("button") else st.buttons
        axes = {"lx": st.lx, "ly": st.ly, "rx": st.rx, "ry": st.ry, "lt": st.lt, "rt": st.rt}
        if g.HasField("joystick"):
            j = g.joystick
            axes.update(lx=j.left_x, ly=j.left_y, rx=j.right_x, ry=j.right_y)
        if g.HasField("trigger"):
            axes.update(lt=g.trigger.left_trigger, rt=g.trigger.right_trigger)
        ev["buttons"] = f"0x{buttons:08x}"
        self._diff(st, buttons, axes, ev)
        return ev
