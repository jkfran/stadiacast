"""The game session: StartGame, the proxied InitializationRequest, the second ICE/DTLS session, input on
its 0x66 channel, the RPC channel, rumble with the haptics watchdog, and the game's focus: asking for it
and what the controller's input is while the game has it."""

from __future__ import annotations

import asyncio
import json

import pytest

from stadiacast import controller, game_session
from stadiacast.game_session import FOCUS_TRIES
from stadiacast.gamepad import Button, GamepadState
from tests.helpers import connect_firmware_flow, make_receiver, single, wait_for

A, B, X, STADIA = int(Button.A), int(Button.B), int(Button.X), int(Button.STADIA)


def test_start_game_sent_once_ready_and_its_reply_held(tmp_path):
    """--start-game: DisplayToController #8 StartGame {key, 1} goes out once per boot,
    start_game_delay after READY (the first keepalive / time request), never before;
    the controller holds the reply until GAME_STARTED, which ends it OK.
    POST /_start_game sends one by hand."""

    async def run():
        rx = make_receiver(
            tmp_path, display_rpc_delay=0.05, display_rpc_interval=0.1, start_game="auto", start_game_delay=0.1
        )
        await rx.start()
        fc = await connect_firmware_flow(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            await asyncio.sleep(0.3)
            assert fc.start_game_requests == []
            assert single(rx).session["game"]["state"] == "idle"
            assert (await fc.keepalive())["code"] == 0  # R/C/READY seen by the receiver
            await wait_for(lambda: fc.start_game_requests)
            req = fc.start_game_requests[0]
            g = single(rx).session["game"]
            assert req["number"] == 1
            assert req["key"] == g["key"]
            assert 0 < len(req["key"]) <= 23
            assert g["state"] == "start-game-sent"
            assert g["start_game_ticket"] == req["ticket"]
            rec = next(r for r in rx.log.records if r["event"] == "rpc_out" and r.get("purpose") == "start_game")
            assert bytes.fromhex(rec["record"])[2:4] == b"\x75\x00"  # display RPC id
            # READY traffic and input go on while the reply is held; still one StartGame
            # (input moves the display state READY -> input, which re-runs the StartGame check)
            assert (await fc.keepalive())["code"] == 0
            await fc.get_current_time()
            assert fc.send_input_rpc(buttons=0x1)
            assert (await rx.wait_event(5))["pressed"] == [0]
            assert single(rx).session["display"]["state"] == "input"
            await asyncio.sleep(0.3)
            assert len(fc.start_game_requests) == 1
            assert g["state"] == "start-game-sent"
            assert fc.finish_start_game(ok=True)
            await wait_for(lambda: single(rx).session["game"]["state"] == "game-started")
            assert g["result"]["code"] == 0
            assert g["result"]["after_s"] >= 0
            assert any(r["event"] == "game_started" for r in rx.log.records)
            # by hand: refused by the fake (no longer in BROWSE), reported as a failure
            port = rx.http.http_ports[0]
            st, _, body = await fc.request("POST", "whatever.local", "/_start_game?key=manual-1", port=port, tls=False)
            assert st == 200
            assert b'"sent": true' in body
            await wait_for(lambda: single(rx).session["game"]["state"] == "game-start-failed")
            assert fc.start_game_requests[-1]["key"] == "manual-1"
            assert g["result"]["code"] == 9
            st, _, _ = await fc.request("POST", "whatever.local", "/_start_game?key=" + "k" * 24, port=port, tls=False)
            assert st == 400
            st, _, _ = await fc.request("GET", "whatever.local", "/_start_game", port=port, tls=False)
            assert st == 405
            # a new boot: fresh game session, one more automatic StartGame with a new key
            fc.close()
            fc = await connect_firmware_flow(rx)
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            assert single(rx).session["game"]["state"] == "idle"
            assert single(rx).session["game"]["start_game_sent"] == 0
            assert (await fc.keepalive())["code"] == 0
            await wait_for(lambda: fc.start_game_requests)
            await asyncio.sleep(0.3)
            assert len(fc.start_game_requests) == 1
            assert fc.start_game_requests[0]["key"] != req["key"]
            assert single(rx).session["game"]["start_game_sent"] == 1
            assert single(rx).session["game"]["state"] == "start-game-sent"
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_game_session_initialization_request_answered_with_a_second_endpoint(tmp_path):
    """After StartGame the controller's StreamingClient sends its InitializationRequest
    through the display link (ControllerToDisplay #1 ProxyRequest, inner RpcMessage);
    the answer (DisplayToController #1, inner response on the inner ticket) points at
    the game endpoint: its own UDP port, certificate and a 6-char ICE ufrag."""

    async def run():
        rx = make_receiver(
            tmp_path, display_rpc_delay=0.05, display_rpc_interval=0.1, start_game="auto", start_game_delay=0.05
        )
        await rx.start()
        fc = await connect_firmware_flow(rx)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            assert (await fc.keepalive())["code"] == 0
            await wait_for(lambda: fc.start_game_requests)
            key = fc.start_game_requests[0]["key"]
            init = await fc.send_initialization_request(key)
            ans, cand, ge = init["answer"], init["candidate"], single(rx).game.endpoint
            assert init["rpc"]["code"] == 0
            assert init["inner"]["ticket"] == 0
            assert init["inner"]["code"] == 0
            assert ge.local_port != single(rx).endpoint.local_port
            assert (cand.local_endpoint_ip, cand.local_endpoint_port) == ("127.0.0.1", ge.local_port)
            assert ans.ice_ufrag == ge.ufrag
            assert len(ans.ice_ufrag) == 6
            assert ans.ice_password == ge.pwd
            assert ans.fingerprint == single(rx).game.cert.fingerprint != single(rx).cert.fingerprint
            assert ans.raw_dtls  # echoed from the game offer
            assert ge.remote.ufrag == fc.game_endpoint.ufrag
            assert ge.remote.fingerprint == fc.game_endpoint.cert.fingerprint
            assert not ge.controlling
            assert ge.dtls_role == "server"
            g = single(rx).session["game"]
            assert g["state"] == "init-answered"
            assert g["init_answered"] == 1
            assert g["proxy"]["key"] == key
            assert g["init"] == {"version": 1, "f3": 7, "f4": "fake-f4"}
            assert g["udp"] == ["127.0.0.1", ge.local_port]
            rec = [r for r in rx.log.records if r["event"] == "rpc_out" and r.get("purpose") == "proxy_response"][-1]
            assert bytes.fromhex(rec["record"])[2:4] == b"\x75\x00"
            assert next(r for r in rx.log.records if r["event"] == "game_init_answered")["too_long"] is None
            # a new game session: fresh ICE credentials on the same socket
            init2 = await fc.send_initialization_request(key)
            assert init2["answer"].ice_ufrag != ans.ice_ufrag
            assert init2["candidate"].local_endpoint_port == ge.local_port
            assert ge.remote.ufrag == fc.game_endpoint.ufrag
            assert g["init_answered"] == 2
            # malformed / unknown proxied payloads
            p = rx.protos
            bad = p.ControllerToDisplay()
            bad.proxy_request.f1 = 1
            bad.proxy_request.body = b"\xff\xff"
            assert (await fc.rpc_call(bad))["code"] == 3  # INVALID_ARGUMENT
            bad.proxy_request.body = p.rpc_request(9, p.StreamerRequest())
            rpc = await fc.rpc_call(bad)
            inner = p.parse_rpc(rpc["payload"].proxy_response.data, p.StreamerResponse)
            assert rpc["code"] == 0
            assert inner["ticket"] == 9
            assert inner["code"] == 12
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_game_session_connects_starts_the_game_and_carries_input(tmp_path):
    """The whole game phase against the fake's game mode: StartGame -> proxied
    InitializationRequest -> ICE + DTLS (controller = client) to the game endpoint ->
    GAME_STARTED answers StartGame; input then arrives on the game session's 0x66
    channel (RTP-in-WireHeader2 or the bare message) and is acked the same way; the
    display link keeps working; a request on the game RPC channel gets an empty OK."""

    async def run(framing: str, sub: str):
        (tmp_path / sub).mkdir()
        rx = make_receiver(
            tmp_path / sub, display_rpc_delay=0.05, display_rpc_interval=0.1, start_game="auto", start_game_delay=0.05
        )
        await rx.start()
        fc = await connect_firmware_flow(rx, game_mode=True, game_framing=framing)
        try:
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            assert (await fc.keepalive())["code"] == 0
            await wait_for(lambda: single(rx).session["game"]["state"] in ("game-started", "game-start-failed"), 8)
            g = single(rx).session["game"]
            assert g["state"] == "game-started"
            assert fc.game_error is None
            assert fc.app_state == "in_game"
            assert single(rx).game.endpoint.dtls.role == "server"
            assert fc.game_endpoint.dtls.role == "client"
            assert g["connected"]["fingerprint_verified"] is True
            assert g["connected"]["since_init_s"] >= 0
            names = [r["event"] for r in rx.log.records]
            assert names.index("game_init_answered") < names.index("game_connected") < names.index("game_started")
            assert single(rx).endpoint.stats["dtls_in"] > 0
            assert single(rx).game.endpoint.stats["dtls_in"] > 0
            # input on the game session
            seq = fc.send_game_input(buttons=0x1000, lx=500)
            ev = await rx.wait_event(5)
            assert ev["via"] == "game"
            assert ev["type"] == "gamepad"
            assert ev["pressed"] == [12]
            assert ev["axes"]["lx"] == 500
            assert await fc.wait_game_ack(5) == seq
            seq = fc.send_game_input(buttons=0)
            ev = await rx.wait_event(5)
            assert ev["released"] == [12]
            assert await fc.wait_game_ack(5) == seq
            assert g["input_framing"] == framing
            assert g["wire_in"] == {"0x0066": 2}
            assert g["acks_sent"] == 2
            assert fc.game_framing_errors == 0
            assert fc.game_rx_framing == [framing, framing]
            # the display link is untouched
            assert (await fc.keepalive())["code"] == 0
            assert fc.send_input_rpc(buttons=0x8000)
            ev = await rx.wait_event(5)
            assert ev["type"] == "rpc_input"
            assert ev["pressed"] == [15]
            # the game RPC channel: 0xFFFA answered on 0xFFFA, 0x74 on 0x75
            assert fc.send_game_rpc(0xFFFA, ticket=5)
            assert fc.send_game_rpc(0x74, ticket=6)
            await wait_for(lambda: len(fc.game_rpc_in) == 2)
            assert [(i, m["response"]["ticket"]) for i, m in fc.game_rpc_in] == [(0xFFFA, 5), (0x75, 6)]
            for _, m in fc.game_rpc_in:  # an empty OK: code 0 (to_dict shows the enum name), no payload
                assert m["response"].get("code", "OK") == "OK"
                assert "payload" not in m["response"]
            assert g["rpc_in"] == 2
            assert g["rpc_out"] == 2
            assert g["rpc_kinds"] == {"request": 2}
            rx.cfg.game_rpc_reply = "unimplemented"
            assert fc.send_game_rpc(0xFFFA, ticket=7)
            await wait_for(lambda: len(fc.game_rpc_in) == 3)
            assert fc.game_rpc_in[-1][1]["response"]["code"] == "UNIMPLEMENTED"
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run("rtp", "rtp"))
    asyncio.run(run("raw", "raw"))


def test_rumble_on_the_game_session_and_the_watchdog_refresh(tmp_path):
    """POST /_rumble -> InputFeedbackMessage_V2.gamepad_vibration on the game session's
    0x66 channel (the framing and gamepad id of the controller's own input).  A level
    longer than the haptics watchdog stays on because it is re-sent; `ms` ends it with
    an explicit 0/0; without `ms` it is held until the next call."""

    async def run():
        rx = make_receiver(
            tmp_path,
            display_rpc_delay=0.05,
            display_rpc_interval=0.1,
            start_game="auto",
            start_game_delay=0.05,
            rumble_refresh=0.2,
        )
        await rx.start()
        fc = await connect_firmware_flow(rx, game_mode=True, game_framing="raw", haptics_watchdog=0.5)
        port = rx.http.http_ports[0]

        async def rumble(body, method="POST"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            st, _, out = await fc.request(
                method, "whatever.local", "/_rumble", raw, "application/json", port=port, tls=False
            )
            return st, (json.loads(out) if out else None)

        try:
            st, out = await rumble({"left": 1000, "right": 1000})
            assert st == 409
            assert out["sent"] is False
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            assert (await fc.keepalive())["code"] == 0
            await wait_for(lambda: single(rx).session["game"]["state"] == "game-started", 8)
            fc.send_game_input(gid=2, buttons=0)  # the controller's own series: raw, gamepad 2
            await rx.wait_event(5)
            # a short pulse, stopped by our 0/0 (not by the watchdog)
            st, out = await rumble({"left": 65535, "right": 32768, "ms": 300})
            assert st == 200
            assert out["sent"]
            assert out["framing"] == "raw"
            await wait_for(lambda: fc.motors == (65535, 32768))
            vib = fc.game_feedback[-1].gamepad_vibration
            assert (vib.id, vib.left_motor_speed, vib.right_motor_speed) == (2, 65535, 32768)
            await wait_for(lambda: fc.motors == (0, 0), 2)
            assert fc.watchdog_expired == 0
            # sustained, 3 watchdog periods: kept on by the refresh, then stopped
            writes = fc.motor_writes
            st, _ = await rumble({"left": 20000, "right": 20000, "ms": 1500})
            await asyncio.sleep(1.2)
            assert st == 200
            assert fc.motors == (20000, 20000)
            assert fc.watchdog_expired == 0
            await wait_for(lambda: fc.motors == (0, 0), 2)
            assert fc.watchdog_expired == 0
            assert fc.motor_writes - writes >= 7
            assert any(r["event"] == "rumble_done" for r in rx.log.records)
            # held until changed (query form), then stopped
            st, _, _ = await fc.request("POST", "whatever.local", "/_rumble?left=1000&right=0", port=port, tls=False)
            await asyncio.sleep(0.8)
            assert st == 200
            assert fc.motors == (1000, 0)
            assert fc.watchdog_expired == 0
            st, out = await rumble({"left": 0, "right": 0})
            await wait_for(lambda: fc.motors == (0, 0))
            writes = fc.motor_writes
            await asyncio.sleep(0.5)
            assert fc.motor_writes == writes
            assert out["rumble"]["left"] == 0
            # without the refresh the watchdog would stop it (the fake models the 5000 ms timer)
            rx.cfg.rumble_refresh = 10.0
            await rumble({"left": 5000, "right": 5000})
            await wait_for(lambda: fc.watchdog_expired == 1 and fc.motors == (0, 0), 2)
            await rumble({"left": 0, "right": 0})
            # per-call framing: RTP to a session reading bare messages is dropped, raw moves the motors
            assert fc.game_framing_errors == 0
            assert set(fc.game_rx_framing) == {"raw"}
            writes = fc.motor_writes
            st, out = await rumble({"left": 3000, "right": 3000, "ms": 200, "framing": "rtp"})
            await asyncio.sleep(0.4)
            assert st == 200
            assert out["framing"] == "rtp"
            assert fc.motor_writes == writes
            assert fc.game_framing_errors >= 2
            st, out = await rumble({"left": 3000, "right": 3000, "ms": 200, "framing": "raw"})
            await wait_for(lambda: fc.motors == (3000, 3000))
            await wait_for(lambda: fc.motors == (0, 0))
            assert out["framing"] == "raw"
            assert fc.watchdog_expired == 1
            # every series is new: strictly increasing sequence numbers
            seqs = fc.game_feedback_seqs
            assert seqs == sorted(set(seqs))
            assert seqs[0] == 1
            # bad input: rejected before anything is sent
            writes, sent = fc.motor_writes, single(rx).session["game"]["rumble"]["sent"]
            assert (await rumble({"left": 70000, "right": 0}))[0] == 400
            assert (await rumble({"left": 1, "right": 1, "ms": 0}))[0] == 400
            for ms in (b"NaN", b"Infinity", b"1e300", b"3600001"):
                assert (await rumble(b'{"left": 9, "right": 9, "ms": ' + ms + b"}"))[0] == 400
            st, _, _ = await fc.request(
                "POST", "whatever.local", "/_rumble?left=9&right=9&ms=inf", port=port, tls=False
            )
            assert st == 400
            assert (await rumble({"left": 9, "right": 9, "framing": "smoke"}))[0] == 400
            assert (await rumble(b"{nope"))[0] == 400
            await asyncio.sleep(0.1)
            assert fc.motor_writes == writes
            assert single(rx).session["game"]["rumble"]["sent"] == sent
            assert fc.motors == (0, 0)
            st, out = await rumble(b"", method="GET")
            assert st == 200
            assert out["game_state"] == "game-started"
            assert (await rumble(b"", method="PUT"))[0] == 405
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


async def _start_a_game(tmp_path, prepare=None, **overrides):
    """A receiver and a lab controller whose game session has started. ``prepare`` is given the
    controller before the receiver has seen it READY, which is before anything of the game."""
    rx = make_receiver(
        tmp_path,
        display_rpc_delay=0.05,
        display_rpc_interval=0.1,
        start_game="auto",
        start_game_delay=0.05,
        **overrides,
    )
    await rx.start()
    fc = await connect_firmware_flow(rx, game_mode=True, game_framing="raw")
    if prepare is not None:
        prepare(fc)
    await asyncio.wait_for(fc.display_ready.wait(), 5)
    assert (await fc.keepalive())["code"] == 0
    await wait_for(lambda: single(rx).session["game"]["state"] == "game-started", 8)
    return rx, fc


def _focus_requests_sent(rx) -> int:
    return sum(1 for r in rx.log.records if r["event"] == "rpc_out" and r.get("purpose") == "focus_game")


def _input(rx) -> GamepadState | None:
    """The controller's input as the receiver has it, ``None`` before the first report."""
    latest = single(rx).latest_input
    return None if latest is None else latest[0]


def test_the_focus_is_asked_for_when_the_game_has_started_and_only_with_the_flag(tmp_path):
    """--focus-game: DisplayToController #4 focus_game follows the OK to StartGame, as a request with
    an empty message, and the controller's OK makes the game session the input's. Without the flag
    nothing is asked, and the input stays the display link's."""

    async def run(sub: str, focus_game: bool):
        (tmp_path / sub).mkdir()
        rx, fc = await _start_a_game(tmp_path / sub, focus_game=focus_game)
        try:
            g = single(rx).session["game"]
            if not focus_game:
                await asyncio.sleep(0.3)
                assert fc.focus_requests == [] and fc.focus == "menu"
                assert g["focus"] == "menu" and not single(rx).game.focused
                assert rx.log.counts.get("game_focus_requested", 0) == 0
                return
            await wait_for(lambda: g["focus"] == "game")
            assert fc.focus_requests == ["game"] and fc.focus == "game"
            assert single(rx).game.focused
            names = [r["event"] for r in rx.log.records]
            assert names.index("game_started") < names.index("game_focus_requested") < names.index("game_focused")
            rec = next(r for r in rx.log.records if r["event"] == "rpc_out" and r.get("purpose") == "focus_game")
            assert rec["kind"] == "request" and rec["msg"] == {"focus_game": {}}
            assert bytes.fromhex(rec["record"])[2:4] == b"\x75\x00"  # the display's RPC id
            asked = next(r for r in rx.log.records if r["event"] == "game_focus_requested")
            assert (asked["ticket"], asked["tries"], asked["key"]) == (rec["ticket"], 1, g["key"])
            await asyncio.sleep(0.3)  # answered: nothing is asked again
            assert fc.focus_requests == ["game"]
            fc.send_game_message(gid=1, buttons=A)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A))
            fc.send_gamepad(buttons=0x10)  # the input protocol on the display link has a decoder of its own
            await wait_for(lambda: single(rx).input.gamepads)
            # a new boot starts with the display's focus and nothing read, and asks again once its game has started
            fc.close()
            fc = await connect_firmware_flow(rx, game_mode=True, game_framing="raw")
            await asyncio.wait_for(fc.display_ready.wait(), 5)
            assert single(rx).session["game"]["focus"] == "menu" and _input(rx) is None
            for decoder in (single(rx).game.input, single(rx).input):
                assert decoder.gamepads == {} and not decoder._read
            assert (await fc.keepalive())["code"] == 0
            await wait_for(lambda: single(rx).session["game"]["focus"] == "game", 8)
            assert fc.focus_requests == ["game"]
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run("without", False))
    asyncio.run(run("with", True))


def test_a_focus_request_that_is_lost_is_sent_again(tmp_path, monkeypatch):
    """The request is one datagram. With no answer in FOCUS_ANSWER_TIMEOUT it goes out again, and
    the controller that then hears it is in the game's focus."""
    monkeypatch.setattr(game_session, "FOCUS_ANSWER_TIMEOUT", 0.1)

    async def run():
        rx, fc = await _start_a_game(tmp_path, lambda fc: setattr(fc, "focus_lose_requests", 2), focus_game=True)
        try:
            g = single(rx).session["game"]
            await wait_for(lambda: g["focus"] == "game")
            assert fc.focus_requests == ["game"]  # the third was heard
            assert _focus_requests_sent(rx) == 3
            unanswered = [r for r in rx.log.records if r["event"] == "game_focus_unanswered"]
            assert [(r["tries"], r["again"] is not None) for r in unanswered] == [(1, True), (2, True)]
            asked = [r for r in rx.log.records if r["event"] == "game_focus_requested"]
            assert [r["tries"] for r in asked] == [1, 2, 3]
            await asyncio.sleep(0.3)  # answered: the watch is over
            assert _focus_requests_sent(rx) == 3
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_a_controller_that_never_answers_is_asked_a_few_times_and_no_more(tmp_path, monkeypatch):
    monkeypatch.setattr(game_session, "FOCUS_ANSWER_TIMEOUT", 0.05)

    async def run():
        rx, fc = await _start_a_game(tmp_path, lambda fc: setattr(fc, "focus_lose_requests", 99), focus_game=True)
        try:
            await wait_for(lambda: rx.log.counts.get("game_focus_unanswered", 0) == FOCUS_TRIES)
            await asyncio.sleep(0.3)
            assert _focus_requests_sent(rx) == FOCUS_TRIES == 4
            last = [r for r in rx.log.records if r["event"] == "game_focus_unanswered"][-1]
            assert (last["tries"], last["again"]) == (FOCUS_TRIES, None)
            assert single(rx).session["game"]["focus"] == "menu" and fc.focus_requests == []
            # the display link is none the worse for it
            assert (await fc.keepalive())["code"] == 0
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_input_on_the_game_session_answers_for_an_ok_that_was_lost(tmp_path, monkeypatch):
    """A controller that heard the request reports on the game session whether or not its OK
    arrives: the first report there of something held or moved is taken for the answer, and
    nothing is asked again. What a game session sends without the focus is no such report: the
    message that says who is there, and a pad at rest. The report that shows the focus is the
    input from the start: a stick that was held on the display link is not let go on the way."""
    monkeypatch.setattr(game_session, "FOCUS_ANSWER_TIMEOUT", 0.2)

    async def run():
        rx, fc = await _start_a_game(tmp_path, lambda fc: setattr(fc, "focus_lose_answers", 99), focus_game=True)
        try:
            cs = single(rx)
            g = cs.session["game"]
            await wait_for(lambda: fc.focus_requests)  # heard: the game has the focus, and no OK will come
            fc.send_game_message(gid=1, device_presence=True, device_type=2)
            fc.send_game_input(gid=1)
            await wait_for(lambda: g["input_messages"] == 2)
            assert g["focus"] == "menu" and rx.log.counts.get("game_focused", 0) == 0
            assert fc.send_input_rpc(lx=30000)
            await wait_for(lambda: _input(rx) == GamepadState(lx=30000))
            states: list[GamepadState] = []
            set_input = cs._set_input
            cs._set_input = lambda state: (states.append(state), set_input(state))[1]
            fc.send_game_message(gid=1, axis_left_x=30000, buttons=A)
            await wait_for(lambda: g["focus"] == "game")
            focused = next(r for r in rx.log.records if r["event"] == "game_focused")
            assert focused.get("ticket") is None and focused["input_message"] == 3
            assert states == [GamepadState(buttons=A, lx=30000)]
            sent = _focus_requests_sent(rx)
            await asyncio.sleep(0.5)  # past the time another request would have gone out
            assert _focus_requests_sent(rx) == sent and cs.game._focus_asked is None
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_input_on_the_game_session_outweighs_a_request_that_was_refused(tmp_path, monkeypatch):
    """The first request is heard and its OK lost, the second is refused, as by a controller
    that will not be told twice. Whatever the refusal meant, the controller's input on the game
    session says where the focus is."""
    monkeypatch.setattr(game_session, "FOCUS_ANSWER_TIMEOUT", 0.1)

    def lose_the_ok_and_refuse_the_rest(fc):
        fc.focus_lose_answers, fc.focus_refuse_again = 1, 9

    async def run():
        rx, fc = await _start_a_game(tmp_path, lose_the_ok_and_refuse_the_rest, focus_game=True)
        try:
            g = single(rx).session["game"]
            await wait_for(lambda: rx.log.counts.get("game_focus_failed", 0) == 1)
            await asyncio.sleep(0.3)
            assert g["focus"] == "menu" and _focus_requests_sent(rx) == 2  # refused: not asked a third time
            assert fc.focus_requests == ["game", "game"] and fc.focus == "game"
            fc.send_game_message(gid=1, axis_left_x=-700)
            await wait_for(lambda: g["focus"] == "game")
            assert _input(rx) == GamepadState(lx=-700)
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_a_focus_that_is_refused_is_not_asked_for_again(tmp_path, monkeypatch):
    monkeypatch.setattr(game_session, "FOCUS_ANSWER_TIMEOUT", 0.1)

    async def run():
        rx, fc = await _start_a_game(tmp_path, lambda fc: setattr(fc, "focus_refuse", 9), focus_game=True)
        try:
            await wait_for(lambda: rx.log.counts.get("game_focus_failed", 0) == 1)
            failed = next(r for r in rx.log.records if r["event"] == "game_focus_failed")
            assert (failed["code"], failed["error_message"]) == (9, "refused by the lab controller")
            await asyncio.sleep(0.3)
            assert fc.focus_requests == ["game"] and _focus_requests_sent(rx) == 1
            assert single(rx).session["game"]["focus"] == "menu" and fc.focus == "menu"
            # the input is the display link's, as it was
            assert fc.send_input_rpc(buttons=A, lx=1234)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A, lx=1234))
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_the_focus_is_the_displays_again_when_the_game_session_closes(tmp_path):
    """A game session that ends takes the game's focus with it. A request that was still waiting
    for its answer is not sent again, and an OK that comes after all finds no game to have it."""

    async def run(sub: str, answered: bool):
        (tmp_path / sub).mkdir()
        lose = 0 if answered else 99
        rx, fc = await _start_a_game(
            tmp_path / sub, lambda fc: setattr(fc, "focus_lose_requests", lose), focus_game=True
        )
        try:
            cs = single(rx)
            g = cs.session["game"]
            await wait_for(lambda: (g["focus"] == "game") if answered else _focus_requests_sent(rx) == 1)
            asked = next(r for r in rx.log.records if r["event"] == "game_focus_requested")
            assert answered or cs.game._focus_watch is not None
            fc.close_game()
            await wait_for(lambda: g["state"] == "game-closed")
            assert g["focus"] == "menu" and not cs.game.focused
            assert cs.game._focus_watch is None and cs.game._focus_asked is None  # nothing is asked again
            cs.game.on_focus_game_response(asked["ticket"], {"code": 0})
            assert g["focus"] == "menu" and not cs.game.focused
            late = [r for r in rx.log.records if r["event"] == "game_focus_late"]
            assert [(r["ticket"], r["game_state"]) for r in late] == [(asked["ticket"], "game-closed")]
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run("answered", True))
    asyncio.run(run("waiting", False))


def test_with_the_focus_each_link_says_its_own_part_of_the_input(tmp_path, monkeypatch):
    """While a game has the focus the sticks, the triggers and a game's buttons are the game
    session's, whose messages name what changed. The display link goes on reporting, and of what
    it says only the display's own buttons are the input."""
    monkeypatch.setattr(game_session, "FOCUS_QUIET", 60)  # however long the steps of this test take

    async def run():
        rx, fc = await _start_a_game(tmp_path, focus_game=True)
        try:
            g = single(rx).session["game"]
            await wait_for(lambda: g["focus"] == "game")
            fc.send_game_message(gid=1, device_presence=True, device_type=2)  # who is there: no report
            await wait_for(lambda: g["input_messages"] == 1)
            assert _input(rx) is None
            assert fc.send_input_rpc(buttons=B, lx=1000, lt=9)  # not the display link's to say any more
            await wait_for(lambda: _input(rx) is not None)
            assert _input(rx) == GamepadState()
            fc.send_game_message(gid=1, axis_left_x=20000, trigger_right=200)
            await wait_for(lambda: _input(rx) == GamepadState(lx=20000, r2=200))
            fc.send_game_message(gid=1, buttons=A | STADIA)  # the buttons alone: the stick stands
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A, lx=20000, r2=200))
            assert fc.send_input_rpc(buttons=STADIA | B, ly=-5)  # Stadia is the display link's to say
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A | STADIA, lx=20000, r2=200))
            fc.send_game_message(gid=1, axis_left_x=0)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A | STADIA, r2=200))
            assert fc.send_input_rpc(buttons=0)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A, r2=200))
            live = rx.live_state()["controllers"]["c0"]["input"]
            assert (live["held"], live["lx"], live["r2"]) == (["a"], 0, 200)
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_the_input_changes_hands_with_the_focus(tmp_path):
    """The moment a game gets the focus the input is its session's: a pad at rest until that says
    otherwise, whatever the display link last said of a stick. When the game session ends nothing
    is held until the display link reports again: a session that is gone cannot say that a stick
    was let go."""

    async def run():
        rx, fc = await _start_a_game(tmp_path)  # without the flag: the focus moves when the test asks
        try:
            cs = single(rx)
            assert fc.send_input_rpc(buttons=A | STADIA, lx=30000)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A | STADIA, lx=30000))
            assert cs.game.send_focus_game() is not None
            await wait_for(lambda: cs.game.focused)
            assert _input(rx) == GamepadState(buttons=STADIA)
            fc.send_game_message(gid=1, axis_right_y=-9, buttons=B)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=B | STADIA, ry=-9))
            fc.close_game()
            await wait_for(lambda: cs.session["game"]["state"] == "game-closed")
            assert not cs.game.focused and _input(rx) == GamepadState()
            assert fc.send_input_rpc(buttons=X, lx=5)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=X, lx=5))
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_a_message_that_comes_again_with_each_series_is_one_report(tmp_path):
    """A series holds every message the display has not acknowledged yet. Each is one report
    however often it comes, and the acknowledgement of a series ends the repeating."""

    async def run():
        rx, fc = await _start_a_game(tmp_path, focus_game=True)
        try:
            cs = single(rx)
            await wait_for(lambda: cs.game.focused)
            for x in (100, 200, 300):  # before an acknowledgement can come back: 1, 2 and 3 messages
                fc.send_game_message(gid=1, axis_left_x=x)
            assert len(fc.game_unacked) == 3
            events = [await rx.wait_event(5) for _ in range(3)]
            assert [(ev["via"], ev["axes"]["lx"]) for ev in events] == [("game", x) for x in (100, 200, 300)]
            assert [ev["axes_changed"] for ev in events[1:]] == [["lx"], ["lx"]]
            await wait_for(lambda: not fc.game_unacked)
            assert (cs.game.input.stats["gamepad"], cs.game.input.stats["repeated"]) == (3, 3)
            assert rx.status()["controllers"]["c0"]["game_input_stats"]["repeated"] == 3
            fc.send_game_message(gid=1, axis_left_x=400)  # what was acknowledged does not come again
            assert (await rx.wait_event(5))["axes"]["lx"] == 400
            assert cs.game.input.stats["repeated"] == 3 and _input(rx) == GamepadState(lx=400)
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_the_log_keeps_some_of_the_game_sessions_reports(tmp_path, monkeypatch):
    """With the focus a report comes for every reading of the controls. The log keeps the ones that
    press or release a button and one in a while of the rest, and of the payloads the first three
    and one in a while. Every report is the input, and goes on to whatever reads the events. What
    the controller acknowledges is written each time, and a report the log was still owed is
    written when the receiver stops."""
    monkeypatch.setattr(controller, "GAME_REPORT_LOG_GAP", 60)
    monkeypatch.setattr(game_session, "GAME_PAYLOAD_LOG_GAP", 60)

    def inputs(rx) -> list[dict]:
        return [r for r in rx.log.records if r["event"] == "input"]

    async def run():
        rx, fc = await _start_a_game(tmp_path, focus_game=True)
        try:
            await wait_for(lambda: single(rx).game.focused)
            for x in range(1, 9):
                fc.send_game_message(gid=1, axis_left_x=x)
            fc.send_game_message(gid=1, buttons=A)
            fc.send_game_message(gid=1, axis_left_x=99)
            fc.send_game_message(gid=1, buttons=0)
            events = [await rx.wait_event(5) for _ in range(11)]
            assert [ev["axes"]["lx"] for ev in events] == [*range(1, 9), 8, 99, 99]
            assert _input(rx) == GamepadState(lx=99)
            assert [(r["axes"]["lx"], r["pressed"], r["released"]) for r in inputs(rx)] == [
                (1, [], []),
                (8, [12], []),
                (99, [], [12]),
            ]
            assert single(rx).session["game"]["input_messages"] == 11
            # what the controller acknowledges of the display's series is written the first time it says so
            assert fc.send_game_ack(1) and fc.send_game_ack(2) and fc.send_game_ack(2)
            await wait_for(lambda: single(rx).session["game"]["input_messages"] == 14)
            payloads = [r for r in rx.log.records if r["event"] == "game_input"]
            assert [(r["n"], r["n_events"], r["repeated"], r["ack"]) for r in payloads] == [
                (1, 1, 0, None),
                (2, 1, 1, None),
                (3, 1, 2, None),
                (12, 0, 0, 1),
                (13, 0, 0, 2),
            ]
            # the display link's reports are all written, as they were
            for lx in (1, 2, 3):
                assert fc.send_input_rpc(lx=lx)
            await wait_for(lambda: len(inputs(rx)) == 6)
            fc.send_game_message(gid=1, axis_left_x=123)  # held back for longer than this test lasts
            await wait_for(lambda: single(rx).session["game"]["input_messages"] == 15)
            assert len(inputs(rx)) == 6
        finally:
            fc.close()
            await rx.stop()
        assert inputs(rx)[-1]["axes"]["lx"] == 123 and len(inputs(rx)) == 7

    asyncio.run(run())


def test_the_last_report_of_a_movement_is_in_the_log(tmp_path, monkeypatch):
    """A stick that is flicked comes back to rest within the time the log keeps one report of.
    The report that says so is written when nothing newer has been: a log whose last word is a
    stick held over would say what never was. A report that was held back is not written after
    a newer one."""
    monkeypatch.setattr(controller, "GAME_REPORT_LOG_GAP", 0.3)  # more than the steps of this test take

    def logged(rx) -> list[tuple[int, list[int]]]:
        return [(r["axes"]["lx"], r["pressed"]) for r in rx.log.records if r["event"] == "input"]

    async def run():
        rx, fc = await _start_a_game(tmp_path, focus_game=True)
        try:
            await wait_for(lambda: single(rx).game.focused)
            for x in (20000, 25000, 0):
                fc.send_game_message(gid=1, axis_left_x=x)
            await wait_for(lambda: _input(rx) == GamepadState())
            assert logged(rx) == [(20000, [])]  # the two that followed are held back
            await wait_for(lambda: len(logged(rx)) == 2)
            assert logged(rx) == [(20000, []), (0, [])]
            await asyncio.sleep(0.5)
            assert len(logged(rx)) == 2  # written once
            fc.send_game_message(gid=1, axis_left_x=1)
            fc.send_game_message(gid=1, axis_left_x=2)  # held back
            fc.send_game_message(gid=1, buttons=A)  # written at once, and says where the stick is
            await wait_for(lambda: len(logged(rx)) == 4)
            await asyncio.sleep(0.5)
            assert logged(rx)[2:] == [(1, []), (2, [12])]
            fc.send_game_message(gid=1, axis_left_x=3)
            fc.send_game_message(gid=1, axis_left_x=4)  # held back when the controller is switched off
            await wait_for(lambda: single(rx).session["game"]["input_messages"] == 8)
            assert logged(rx)[4:] == [(3, [])]
            fc.power_off()
            await wait_for(lambda: len(logged(rx)) == 6, 5)
            assert logged(rx)[5] == (4, [])
            names = [r["event"] for r in rx.log.records]  # and it is the last word of the boot that ended
            assert len(names) - names[::-1].index("input") < len(names) - names[::-1].index("boot_state_reset")
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_without_the_focus_the_log_has_every_record_of_the_game_session(tmp_path, monkeypatch):
    """A game session that has not got the focus sends a message at its start and its
    acknowledgements of the rumble: nothing there is thinned, however close together it comes."""
    monkeypatch.setattr(controller, "GAME_REPORT_LOG_GAP", 60)
    monkeypatch.setattr(game_session, "GAME_PAYLOAD_LOG_GAP", 60)

    async def run():
        rx, fc = await _start_a_game(tmp_path)
        try:
            for x in range(1, 7):
                fc.send_game_message(gid=1, axis_left_x=x)
            await wait_for(lambda: single(rx).session["game"]["input_messages"] == 6)
            assert [r["axes"]["lx"] for r in rx.log.records if r["event"] == "input"] == [1, 2, 3, 4, 5, 6]
            assert [r["n"] for r in rx.log.records if r["event"] == "game_input"] == [1, 2, 3, 4, 5, 6]
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_the_display_link_has_the_input_again_when_it_reports_it_and_the_game_session_is_silent(tmp_path):
    """A game's focus can end without a word: its session gone without the close, a controller
    that took the focus back. A stick then shows on the display link while the game session
    says nothing, and the receiver goes by what it is sent. Not by a report that crosses one of
    the game session's, nor by the display's own buttons, nor by a game's part that the display
    link states as it did before: none of those says anything new."""

    async def run():
        rx, fc = await _start_a_game(tmp_path, focus_game=True)
        try:
            cs = single(rx)
            g, display = cs.session["game"], cs.session["display"]

            async def reported(n: int) -> None:
                await wait_for(lambda: display["input_rpc"] == n)

            await wait_for(lambda: cs.game.focused)
            await asyncio.sleep(game_session.FOCUS_QUIET + 0.1)  # the focus is not new any more
            fc.send_game_message(gid=1, axis_left_x=500)
            await wait_for(lambda: _input(rx) == GamepadState(lx=500))
            assert fc.send_input_rpc(buttons=B, lx=-9)  # the game session was heard a moment ago
            await reported(1)
            assert cs.game.focused and _input(rx) == GamepadState(lx=500)
            await asyncio.sleep(game_session.FOCUS_QUIET + 0.1)
            assert fc.send_input_rpc(buttons=B | STADIA, lx=-9)  # a game's part as it was stated before
            await reported(2)
            assert cs.game.focused and _input(rx) == GamepadState(buttons=STADIA, lx=500)
            assert fc.send_input_rpc(buttons=B, lx=-9)  # and the display's own button let go
            await reported(3)
            assert cs.game.focused and _input(rx) == GamepadState(lx=500)
            states: list[GamepadState] = []
            set_input = cs._set_input
            cs._set_input = lambda state: (states.append(state), set_input(state))[1]
            assert fc.send_input_rpc(buttons=X | STADIA, lx=7)  # a game's button and a stick, not as before
            await wait_for(lambda: not cs.game.focused)
            assert g["focus"] == "menu" and cs._game_input is None
            assert states == [GamepadState(buttons=X | STADIA, lx=7)]  # that report, and nothing before it
            lost = [r for r in rx.log.records if r["event"] == "game_focus_lost"]
            assert len(lost) == 1 and lost[0]["quiet_s"] >= game_session.FOCUS_QUIET
            fc.send_game_message(gid=1, axis_left_x=700, buttons=A)  # the game session reports: it has the focus
            await wait_for(lambda: cs.game.focused)
            assert _input(rx) == GamepadState(buttons=A | STADIA, lx=700)
            # a button that the game session held when it went silent is the display link's to let go
            await asyncio.sleep(game_session.FOCUS_QUIET + 0.1)
            assert fc.send_input_rpc(buttons=A, lx=700)
            await wait_for(lambda: not cs.game.focused)
            assert _input(rx) == GamepadState(buttons=A, lx=700)
            assert fc.send_input_rpc()
            await wait_for(lambda: _input(rx) == GamepadState())
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


def test_a_new_game_session_builds_on_nothing(tmp_path):
    """A game that is started again has a session of its own: what the last one's input was is
    forgotten with it, the focus too, and it is asked for anew when the game has started."""

    async def run():
        rx, fc = await _start_a_game(tmp_path, focus_game=True)
        try:
            cs = single(rx)
            await wait_for(lambda: cs.game.focused)
            fc.send_game_message(gid=1, axis_left_x=20000, buttons=A)
            await wait_for(lambda: _input(rx) == GamepadState(buttons=A, lx=20000))
            fc.app_state = "browse"  # the game has stopped: the app takes a StartGame again
            fc.game_unacked.clear()
            assert cs.game.send_start_game() is not None
            await wait_for(lambda: cs.session["game"]["init_answered"] == 2)
            assert cs.game.input.gamepads == {} and _input(rx) == GamepadState()
            await wait_for(lambda: fc.focus_requests == ["game", "game"] and cs.game.focused, 8)
            assert _input(rx) == GamepadState()  # the focus of a session that has reported nothing
            fc.send_game_message(gid=1, axis_left_y=3)  # names the one stick: the rest is at rest
            await wait_for(lambda: _input(rx) == GamepadState(ly=3))
        finally:
            fc.close()
            await rx.stop()

    asyncio.run(run())


@pytest.mark.parametrize("key_given", [False, True])
def test_focus_game_switches_start_game_on(tmp_path, key_given):
    """The focus is a running game's to have: --focus-game alone starts the game, as --gamepad does,
    and leaves a key that was given as it is."""

    async def run():
        rx = make_receiver(tmp_path, focus_game=True, start_game="mine" if key_given else None)
        await rx.start()
        try:
            assert rx.cfg.start_game == ("mine" if key_given else "auto")
            assert rx.log.counts.get("focus_start_game", 0) == (0 if key_given else 1)
            ready = next(r for r in rx.log.records if r["event"] == "ready")
            assert ready["focus_game"] is True and ready["start_game"] == rx.cfg.start_game
        finally:
            await rx.stop()

    asyncio.run(run())
