#!/usr/bin/env python3
"""Offline M05 UART and M11 context evidence from a single Linux run.

Offsets are local to each TX file, at the first byte after 7e. JSONL samples
and bridge writes use host CLOCK_MONOTONIC timestamps (microseconds). A confirmed
change here covers RUDI and the two sampled UART states, never guest visibility.

Diagnostics describe observations, not the current connection state. Console
line numbers order J285 events only. Bridge times date forwarded chunks, not
guest reads. Neither source changes the UART counters or admission gates.

Observed counts include messages before the local ACK gate. Admitted counts
refer to the latest generation. A null peer ACK count means the association is
indeterminate. A null sync bit means no DisplayStatus was observed.

uart_summary counts decoded messages before the KombiSync gate, excluding
RSTP retransmissions. Peer ACKs cover all constituent packets explicitly.
Missing explicit ACKs do not establish packet loss. Admission belongs to
the last local decoder generation. Sample counters can lag the TX capture
and include replays. The summary never participates in confirmation.

Sample ages bound counter changes between two observations. To confirm a
change, require a timed ID1 request, optional retry and ID0 reply before the
matching RUDI 200 on the same live display response subscription. The 201
belongs to the insert, the 200 to the retrieve. Java can also publish a 200
after two 500 ms attempts.
Require a different starting context, fresh, synchronized, peer-acknowledged
statuses on both UARTs and three consecutive heartbeats, age below 12 s and
status age below 4 s.
"""
import argparse
from binascii import crc_hqx
from bisect import bisect_right
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from typing import NamedTuple


SIDES = {"P3853": ("from-ivi", 3), "J285": ("from-j285", 2)}
RSTP_INIT = bytes.fromhex("00 c5 80 80 80 a7 af")
RSTP_INIT_REPLY = bytes.fromhex("01 d1 f1")
SIZES = {1: 5, 2: 4, 3: 13, 4: 4}
STATUS_US = 4_000_000
BEAT_US = 12_000_000
ATTEMPT_US = 500_000


class Packet(NamedTuple):
    offset: int
    sqn: int
    payload: bytes
    continuation: bool
    end: int


class Message(NamedTuple):
    first: int
    last: int
    value: bytes
    generation: int
    admitted: bool

    def display(self):
        state, context, packed = self.value[:3]
        return dict(state=state, context=context, view=packed >> 4, focus=packed & 15)

    @property
    def sync(self):
        return bool(self.value[6] & 2)

    def covered(self, acks):
        if acks is None:
            return None
        return all(i in acks for i in range(self.first, self.last + 1))


def unframe(raw):
    if len(raw) > 520 or raw.endswith(b"\x7d"):
        return None
    frame = re.sub(rb"\x7d(.)", lambda m: bytes([m[1][0] ^ 32]), raw, flags=re.S)
    if len(frame) < 3 or crc_hqx(frame[:-2], 0xffff) != int.from_bytes(frame[-2:], "little"):
        return None
    if frame[0] in (0x10, 0x11, 0x12):
        if len(frame) < 6 or len(frame) != frame[1] + 4 or (frame[0] == 0x11 and len(frame) != 6):
            return None
    return frame


class Stream:
    """Keep RSTP sequence space separate from the local KombiSync ACK gate."""

    def __init__(self, path, display_id):
        self.file = path.name
        self.display_id = display_id
        self.captured = False
        self.size = self.copies = self.data = self.session_start = 0
        self.init_replies = self.channel_controls = 0
        self.active = False
        self.errors = Counter()
        self.invalid = []
        self.inits = []
        self.restarts = []
        self.packets: list[Packet] = []
        self.order = []
        self.ordinals = None
        self.acks = []
        self.ack_ends = {}
        self.buffer = bytearray()
        self.handshake = []
        self.control_spans = []
        self.ids = Counter()
        self.heartbeats: list[Message] = []
        self.repeat_messages: list[Message] = []
        self.displays: list[Message] = []
        self.transactions: list[tuple[int, Message]] = []
        self.repeated = self.generation = 0
        self.reset()
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            self.errors["missing_file"] += 1
            return
        except OSError as exc:
            self.errors[type(exc).__name__] += 1
            return
        self.captured = True
        self.size = len(data)
        offset = 0
        # A CRC-valid final block is evidence even without a following delimiter.
        for raw in data.split(b"\x7e"):
            if raw:
                self.frame(unframe(raw), offset, offset + len(raw))
            offset += len(raw) + 1
        if not self.inits:
            self.errors["missing_rstp_init"] += 1
        if not self.packets:
            self.errors["missing_channel_data"] += 1
        if self.buffer:
            self.errors["partial_message"] += 1
        self.ordinals = self.probe_ordinals()

    def reset(self):
        self.generation += 1
        self.ack = False
        self.admitted = self.consecutive = 0
        self.counter = None

    def frame(self, frame, offset, end):
        if frame is None:
            self.invalid.append(offset)
            # Startup line noise precedes channel traffic in L004 and L006.
            if self.packets or self.acks:
                self.errors["invalid_frame"] += 1
                self.buffer.clear()
            return
        if frame == RSTP_INIT:
            if self.active:
                self.restarts.append(offset)
                self.control_spans.append((dict(kind="rstp_init", offset=offset,
                                                generation=self.generation + 1, cleared_ack=self.ack), end))
            if self.buffer:
                self.errors["partial_message"] += 1
                self.buffer.clear()
            self.inits.append(offset)
            self.session_start = len(self.packets)
            self.active = False
            self.reset()
            return
        if frame == RSTP_INIT_REPLY:
            self.init_replies += 1
            return
        if frame[0] == 0x12 and frame[2] == 1:
            self.channel_controls += 1
            return
        if frame[0] not in (0x10, 0x11) or frame[2] != 1:
            return
        self.active = True
        sqn = frame[3]
        if frame[0] == 0x11:
            self.acks.append((offset, sqn))
            if frame[:3] == b"\x11\x02\x01" and len(frame) == 6:
                self.ack_ends[offset] = end
            return
        self.data += 1
        payload = frame[4:-2]
        if len(self.packets) == self.session_start:
            if sqn:
                self.errors["partial_start"] += 1
        else:
            # Whole multi-packet bursts can repeat. Look back within this
            # sequence window only, so 255 -> 0 starts a new turn.
            back = (self.packets[-1].sqn - sqn) & 255
            index = len(self.packets) - 1 - back
            if back < 128 and index >= self.session_start and self.packets[index].sqn == sqn:
                if self.packets[index].payload == payload:
                    self.copies += 1
                    if self.order[-1] != index:
                        self.order.append(index)
                else:
                    self.errors["conflicting_sqn"] += 1
                    self.buffer.clear()
                return
            if back != 255:
                self.errors["sequence_gap"] += 1
                self.buffer.clear()
        index = len(self.packets)
        self.order.append(index)
        self.packets.append(Packet(offset, sqn, payload, bool(self.buffer), end))
        if not self.buffer:
            self.first = index
        self.buffer.extend(payload)
        while len(self.buffer) >= 3:
            version, kind, size = self.buffer[:3]
            if version != 1 or size != SIZES.get(kind):
                self.errors["invalid_header"] += 1
                self.buffer.clear()
                break
            if len(self.buffer) < size:
                break
            self.accept(kind, bytes(self.buffer[3:size]), index)
            del self.buffer[:size]
            self.first = index

    def accept(self, kind, body, index):
        packet = self.packets[self.first]
        if kind in (1, 4):
            if body != (b"\x01\x04" if kind == 1 else b"\x04"):
                self.errors["invalid_handshake"] += 1
                return
            cleared = kind == 1 and self.ack
            if kind == 1:
                self.reset()
            else:
                self.ack = True
            self.handshake.append(dict(offset=packet.offset, sqn=packet.sqn,
                                       kind="init" if kind == 1 else "ack",
                                       generation=self.generation, cleared_ack=cleared))
            self.control_spans.append((self.handshake[-1], self.packets[index].end))
        elif kind == 2:
            previous = self.heartbeats[-1] if self.heartbeats else None
            if previous and previous.generation == self.generation and previous.value == body:
                self.repeated += 1
                self.repeat_messages.append(Message(self.first, index, body, self.generation, self.ack))
            else:
                self.heartbeats.append(Message(self.first, index, body, self.generation, self.ack))
            if self.ack and self.counter != body[0]:
                if self.counter is None or body[0] != (self.counter + 1) & 255:
                    self.consecutive = 0
                self.admitted += 1
                self.consecutive += 1
                self.counter = body[0]
        elif body[1] != 8:
            self.errors["invalid_payload_size"] += 1
        else:
            self.ids[str(body[0])] += 1
            if body[0] in (self.display_id, 0, 1):
                msg = Message(self.first, index, body[2:], self.generation, self.ack)
                if body[0] == self.display_id:
                    self.displays.append(msg)
                else:
                    self.transactions.append((body[0], msg))

    def probe_ordinals(self):
        """KombiStream ignores only adjacent retries. Keep slots for replayed
        statuses so subsequent sample ordinals still point at the right TX.
        """
        if self.errors or self.restarts:
            return None
        by_packet = defaultdict(list)
        for msg in self.displays:
            if msg.admitted and msg.generation == self.generation:
                by_packet[msg.last].append(msg)
        ordinals = []
        last_handshake = self.handshake[-1]["offset"] if self.handshake else -1
        high = previous = -1
        for index in self.order:
            if index != previous + 1 and self.packets[index].continuation:
                return None
            if index > high:
                high = index
                ordinals.extend(by_packet[index])
            else:
                if self.packets[index].offset <= last_handshake:
                    return None
                # Never credit a retransmission as a new context observation.
                ordinals.extend([None] * len(by_packet[index]))
            previous = index
        return ordinals

    def sample_status(self, state):
        n = state["displays"]
        if not n:
            return "absent", None
        if self.ordinals is None or n > len(self.ordinals):
            return "unknown", None
        msg = self.ordinals[n - 1]
        if msg is None:
            return "replayed", None
        if msg.display() != state["display"] or msg.sync != state["sync"]:
            return "mismatch", None
        return "matched", msg

    def peer_acks(self, peer):
        """Index explicit opposite ACKs. No cumulative delivery or guessed session boundaries."""
        if self.errors or peer.errors or self.restarts or peer.restarts:
            return None
        offsets = {}
        number = -1
        for offset, sqn in peer.acks:
            number = sqn if number < 0 else number + ((sqn - number) & 255)
            offsets.setdefault(number, offset)
        # If a whole extra turn fits, these offsets have more than one assignment.
        if offsets and not number < len(self.packets) <= number + 256:
            return None
        return offsets

    def diagnostics(self):
        """Summarize observed types before the ACK gate, even for partial sessions."""
        if not self.size:
            return None
        # A leading delimiter and the minimum encoded length leave no room for other bytes.
        init_only = self.inits[:1] == [1] and self.size == len(self.inits) * (1 + len(RSTP_INIT))
        kinds = {event["kind"] for event in self.handshake}
        return dict(rstp_init_only=init_only, rstp_init_replies=self.init_replies,
                    channel_1_controls=self.channel_controls, channel_1_data=bool(self.data),
                    channel_1_ack=bool(self.acks), kombi_init="init" in kinds, kombi_ack="ack" in kinds,
                    kombi_heartbeat=bool(self.heartbeats), kombi_data=sum(self.ids.values()),
                    display_status=bool(self.displays))

    def report(self, acks):
        def covered(messages):
            if acks is None:
                return None
            return sum(m.covered(acks) for m in messages)

        changes = []
        previous = None
        for msg in self.displays:
            key = msg.generation, msg.display(), msg.sync
            if key != previous:
                packet = self.packets[msg.first]
                changes.append(dict(offset=packet.offset, sqn=packet.sqn, generation=msg.generation,
                                    **msg.display(), sync=msg.sync, admitted=msg.admitted,
                                    peer_acked=msg.covered(acks)))
                previous = key
        last = self.displays[-1] if self.displays else None
        return dict(file=self.file, bytes=self.size, errors=dict(self.errors), invalid_offsets=self.invalid,
                    rstp=dict(init=len(self.inits), restart_offsets=self.restarts, data=self.data,
                              unique=len(self.packets), retries=self.copies, acks_sent=len(self.acks),
                              peer_acked=len(acks) if acks is not None else None),
                    kombi=dict(generation=self.generation, handshake=self.handshake,
                               init=sum(e["kind"] == "init" for e in self.handshake),
                               acks_sent=sum(e["kind"] == "ack" for e in self.handshake),
                               ack=self.ack, data_ids=dict(self.ids)),
                    heartbeat=dict(observed=len(self.heartbeats), repeated=self.repeated,
                                   admitted=self.admitted, consecutive=self.consecutive,
                                   peer_acked=covered(self.heartbeats)),
                    display=dict(id=self.display_id, observed=len(self.displays),
                                 admitted=sum(m.admitted and m.generation == self.generation
                                              for m in self.displays),
                                 replayed=self.ordinals.count(None) if self.ordinals is not None else None,
                                 last=last.display() if last else None, sync=last.sync if last else None,
                                 peer_acked=covered(self.displays), changes=changes))


def heartbeat_pairs(streams, acks):
    """Compare offsets only inside the same file, using unambiguous counter values."""
    if any(v is None for v in acks.values()):
        return None
    pairs = {}
    for side, stream in streams.items():
        counts = Counter(m.value for m in stream.heartbeats)
        pairs[side] = {m.value: m for m in stream.heartbeats
                       if counts[m.value] == 1 and m.covered(acks[side])}
    mmi, cluster = pairs["P3853"], pairs["J285"]
    common = mmi.keys() & cluster.keys()
    return dict(both_acked=len(common), mmi_first_on_both_logs=sum(
        streams["P3853"].packets[mmi[n].last].offset < acks["J285"][cluster[n].first]
        and acks["P3853"][mmi[n].last] < streams["J285"].packets[cluster[n].first].offset
        for n in common))


def unsigned(value):
    return type(value) is int and value >= 0


def console_report(path):
    """Keep transient listener errors and later connections in console order."""
    events = []
    received = 0
    status = "empty"
    try:
        with path.open("rb") as source:
            for number, raw in enumerate(source, 1):
                if not raw.endswith(b"\n"):
                    status = "truncated"
                    break
                status = "ok"
                line = raw.rstrip(b"\r\n").decode("ascii", "replace")
                if line == "rstp: Got Init Message (45 00 00 00 ) from Esolution":
                    received += 1
                elif line == "rstp: initDoneCallback":
                    events.append(dict(line=number, event="init_done"))
                elif re.fullmatch(r"rstp: start unix Domain Socket '/dev/rstpfpk/kombisync' for channel 0x0?1", line):
                    events.append(dict(line=number, event="socket"))
                elif re.fullmatch(r"rstp: register queue \[\d+\] for channel 0x0?1 \(queue size: \d+\)", line):
                    events.append(dict(line=number, event="queue"))
                elif re.fullmatch(r"rstp: new socket Client: fd \d+, queue \d+, channel 0x0?1 "
                                  r"'/dev/rstpfpk/kombisync'", line):
                    events.append(dict(line=number, event="client"))
                elif line == "rstp: Error: No listener: channel 0x01":
                    events.append(dict(line=number, event="no_listener"))
                elif failure := re.fullmatch(r"Task '(fpkkombisync2server\.[\w.:]+)' failed with exception "
                                             r"'[^']+' \((0x[0-9a-fA-F]+)\)", line):
                    events.append(dict(line=number, event="task_failure", task=failure[1], code=failure[2]))
                elif line.startswith("rstp: Warning: rstp skipped"):
                    warning = re.fullmatch(r"rstp: Warning: rstp skipped bytes for the last 10s: (\d{1,10})", line)
                    if warning:
                        events.append(dict(line=number, event="skipped_bytes_10s", bytes=int(warning[1])))
                    else:
                        events.append(dict(line=number, event="incomplete_warning"))
    except FileNotFoundError:
        return dict(status="missing")
    except OSError as exc:
        return dict(status=type(exc).__name__)
    kinds = {e["event"] for e in events}
    client = None
    if "client" in kinds:
        client = True
    elif status == "ok" and kinds.intersection({"no_listener", "task_failure"}):
        client = False
    return dict(status=status, client_observed=client, received_inits=received, events=events)


def timing_report(path, bridge, flows, *, timeline=None):
    """Validate each cumulative byte count before attributing any chunk times."""
    chunks = {key: dict(count=0, bytes=0) for key in flows}
    positions = {key: [] for key in flows}
    previous = bridge["connected_us"]
    try:
        with path.open("rb") as source:
            for number, line in enumerate(source, 1):
                match = re.fullmatch(rb"(\d{1,20}) (to_mmi|to_cluster) (\d{1,5}) (\d{1,20})\n", line)
                if not match:
                    return dict(status="invalid_record", line=number)
                stamp, key, size, total = int(match[1]), match[2].decode(), int(match[3]), int(match[4])
                if not previous <= stamp <= bridge["closed_us"]:
                    return dict(status="invalid_time", line=number)
                previous = stamp
                info = chunks[key]
                start = info["bytes"]
                if not 0 < size <= 65536 or total != start + size or total > bridge[key]:
                    return dict(status="invalid_count", line=number)
                if not start:
                    if stamp != bridge.get(key + "_first_us"):
                        return dict(status="first_time_mismatch", line=number)
                    info.update(first_us=stamp, first_bytes=size)
                packets = flows[key].packets
                if packets and start <= packets[0].offset < total:
                    info["first_channel_1_data_us"] = stamp
                info["count"] += 1
                info.update(bytes=total, last_us=stamp)
                if timeline is not None:
                    positions[key].append((total, stamp, number))
    except FileNotFoundError:
        return dict(status="missing")
    except OSError as exc:
        return dict(status=type(exc).__name__)
    if any(chunks[key]["bytes"] != bridge[key] for key in flows):
        return dict(status="incomplete")
    if timeline is not None:
        timeline.update({stream.file: positions[key] for key, stream in flows.items()})
    return dict(status="ok" if any(bridge[key] for key in flows) else "empty", **chunks)


def bridge_report(directory, streams, *, timeline=None):
    """Older bridges record totals and connection times without a timing log."""
    try:
        bridge = json.loads((directory / "uart-bridge.json").read_bytes())
    except FileNotFoundError:
        return dict(status="missing")
    except OSError as exc:
        return dict(status=type(exc).__name__)
    except (ValueError, RecursionError):
        return dict(status="invalid_json")
    flows = {"to_cluster": streams["P3853"], "to_mmi": streams["J285"]}
    if not isinstance(bridge, dict) or not all(unsigned(bridge.get(key)) for key in flows):
        return dict(status="invalid_record")
    if "error" in bridge:
        return dict(status="bridge_error")
    for key, stream in flows.items():
        if not stream.captured:
            return dict(status="unavailable_tx", direction=key)
        if bridge[key] != stream.size:
            return dict(status="byte_mismatch", direction=key, recorded=bridge[key])
    times = ("connected_us", "closed_us")
    if not all(unsigned(bridge.get(k)) for k in times) or bridge["connected_us"] > bridge["closed_us"]:
        return dict(status="invalid_time")
    if any(k in bridge for k in ("accepted_us", "delay_ms", "to_cluster_first_us", "to_mmi_first_us")):
        times += ("accepted_us", "delay_ms")
        if (not unsigned(bridge.get("accepted_us")) or not unsigned(bridge.get("delay_ms"))
                or bridge["accepted_us"] + 1000 * bridge["delay_ms"] > bridge["connected_us"]):
            return dict(status="invalid_delay")
        for key in flows:
            stamp = bridge.get(key + "_first_us")
            if bridge[key]:
                if not unsigned(stamp) or not bridge["connected_us"] <= stamp <= bridge["closed_us"]:
                    return dict(status="invalid_first_time", direction=key)
            elif stamp is not None:
                return dict(status="unexpected_first_time", direction=key)
    timing = timing_report(directory / "uart-timing.log", bridge, flows, timeline=timeline)
    legacy = "delay_ms" not in bridge and timing["status"] == "missing"
    status = "ok" if legacy or timing["status"] == "ok" else "unverified_timing"
    return dict(status=status, timing=timing, **{k: bridge[k] for k in times})


def byte_span(chunks, start, end):
    def chunk(offset):
        # Cumulative byte counts are exclusive. A message can span packets
        # and the last packet can itself span several bridge writes.
        return chunks[bisect_right(chunks, offset, key=lambda c: c[0])]

    _, first_us, _ = chunk(start)
    _, stamp, line = chunk(end - 1)
    return first_us, stamp, line


def message_span(stream, msg, timeline):
    """Date the first and last encoded bytes, including escapes and the final CRC."""
    return byte_span(timeline[stream.file], stream.packets[msg.first].offset, stream.packets[msg.last].end)


def uart_summary(side, stream, acks, timeline, samples, report):
    """Separate wire evidence from the local gate and the last asynchronous sample."""
    known = stream.captured and not stream.errors and not stream.restarts
    chunks = timeline.get(stream.file)
    last = samples["last"]
    controls, issues = [], []
    for event, end in stream.control_spans:
        times = byte_span(chunks, event["offset"], end) if chunks else (None, None, None)
        controls.append(dict(event, first_us=times[0], host_us=times[1], line=times[2]))
    if not known:
        issues.append("incomplete_or_restarted_stream")
    if acks is None:
        issues.append("unknown_peer_ack_coverage")
    if any(e["cleared_ack"] for e in controls):
        issues.append("init_cleared_ack")

    def counts(name, messages):
        raw = len(messages) if stream.captured else None
        acked = sum(m.covered(acks) for m in messages) if acks is not None else None
        admitted = report[name]["admitted"] if known else None
        blocked = [m for m in messages if not m.admitted and m.generation == stream.generation]
        confirmed_blocked = sum(m.covered(acks) for m in blocked) if acks is not None and known else None
        earlier = sum(m.generation != stream.generation for m in messages) if known else None
        stamps = [message_span(stream, m, timeline)[1] for m in messages] if chunks else []
        after = sum(t > last["host_us"] for t in stamps) if chunks and last else None
        if confirmed_blocked:
            issues.append(name + "_acked_but_gate_closed")
        return dict(observed=raw, peer_acked=acked, without_explicit_ack=raw - acked if acked is not None else None,
                    admitted=admitted, not_admitted=raw - admitted if known else None,
                    gate_closed=len(blocked) if known else None, peer_acked_gate_closed=confirmed_blocked,
                    prior_generations=earlier, first_host_us=min(stamps, default=None),
                    last_host_us=max(stamps, default=None), forwarded_after_last_sample=after)

    beats = counts("heartbeat", stream.heartbeats + stream.repeat_messages)
    display = counts("display", stream.displays)
    beats["repeated"] = stream.repeated if stream.captured else None
    beats["counter_discontinuities"] = sum(
        a.generation == b.generation and b.value[0] != (a.value[0] + 1) & 255
        for a, b in zip(stream.heartbeats, stream.heartbeats[1:])) if known else None
    if beats["counter_discontinuities"]:
        issues.append("heartbeat_counter_discontinuity")
    display["probe_replays"] = report["display"]["replayed"]
    comparison = samples["display_comparison"][side]
    if comparison.get("mismatch"):
        issues.append("display_sample_mismatch")
    sample = None
    if last:
        state = last[side]
        sample = dict(host_us=last["host_us"], ack=state["ack"], beats=state["beats"], displays=state["displays"])
        if known and not any(e["cleared_ack"] for e in controls):
            if state["beats"] > stream.admitted:
                issues.append("sample_exceeds_admitted_heartbeats")
            if stream.ordinals is not None and state["displays"] > len(stream.ordinals):
                issues.append("sample_exceeds_display_ordinals")
    return dict(to="J285" if side == "P3853" else "P3853", file=stream.file, heartbeat=beats,
                display=display, decoder_ack=stream.ack if known else None, controls=controls,
                last_sample=sample, issues=issues)


def menu_events(streams, acks, timeline):
    if not timeline:
        return None
    events = []
    for side, stream in streams.items():
        for data_id, msg in stream.transactions:
            first_us, stamp, line = message_span(stream, msg, timeline)
            events.append(dict(side=side, id=data_id, subtype=msg.value[0], context=msg.value[1],
                               tid=msg.value[7], value=msg.value.hex(), offset=stream.packets[msg.first].offset,
                               first_us=first_us, host_us=stamp, line=line, generation=msg.generation,
                               admitted=msg.admitted and msg.generation == stream.generation,
                               peer_acked=msg.covered(acks[side])))
    return sorted(events, key=lambda e: e["line"])


def exchange_report(events, request, stop, reply, expected):
    """Keep late UART evidence even for an unmatched RUDI session. Never infer
    a browser session from the low nibble of the shared transaction byte.
    """
    if events is None:
        return dict(status="unverified_timing")
    start = request["host_us"]
    window = [e for e in events if e["host_us"] >= start and (stop is None or e["first_us"] < stop)]
    if not window:
        return dict(status="missing_request")
    kinds = [(e["side"], e["id"], e["subtype"]) for e in window]
    attempts = 2 if len(window) > 1 and kinds[1] == ("P3853", 1, 9) else 1
    chain = window[:attempts + 1]
    tx = chain[0]
    evidence = dict(events=chain)
    if reply and unsigned(reply.get("statusCode")) and reply["statusCode"] == 200:
        evidence.update(rudi_200_us=reply["host_us"], rudi_delay_us=reply["host_us"] - tx["host_us"],
                        rudi_session_id=reply.get("sessionId"),
                        session_match=unsigned(reply.get("sessionId")) and reply["sessionId"] == request["sessionId"])
    if kinds[0] != ("P3853", 1, 1):
        return dict(status="unexpected_request", **evidence)
    if len(chain) == attempts:
        return dict(status="missing_response", **evidence)
    if kinds[attempts] != ("J285", 0, 4):
        return dict(status="unexpected_sequence", **evidence)
    rx = chain[-1]
    evidence["response_delay_us"] = rx["host_us"] - tx["host_us"]
    if any(e["tid"] != tx["tid"] for e in chain):
        return dict(status="tid_mismatch", **evidence)
    # Only the subtype byte may change on a retry.
    if attempts == 2 and chain[1]["value"][2:] != tx["value"][2:]:
        return dict(status="retry_mismatch", **evidence)
    if (tx["context"] != request["context"] or rx["context"] not in expected
            or (reply and rx["context"] != reply.get("context"))):
        return dict(status="context_mismatch", **evidence)
    if (tx["first_us"] <= start or any(a["host_us"] >= b["first_us"] for a, b in zip(chain, chain[1:]))
            or (stop is not None and rx["host_us"] >= stop)):
        return dict(status="indeterminate_order", **evidence)
    if "rudi_200_us" not in evidence:
        return dict(status="no_unique_200", **evidence)
    stamp = reply["host_us"]
    if rx["host_us"] >= stamp:
        status = "response_after_200" if rx["first_us"] > stamp else "indeterminate_order"
        return dict(status=status, **evidence)
    if any(e["first_us"] <= stamp for e in window[len(chain):]):
        return dict(status="ambiguous_exchange", **evidence)
    # Host timestamps can veto a timeout-shaped 200, but cannot date Java's
    # timer or prove that P3853 consumed the forwarded bytes.
    if stamp - start >= 2 * ATTEMPT_US or stamp - chain[-2]["first_us"] >= ATTEMPT_US:
        return dict(status="possible_timeout", **evidence)
    if not all(e["admitted"] and e["peer_acked"] for e in chain):
        return dict(status="unverified_uart", **evidence)
    return dict(status="matched" if evidence["session_match"] else "session_mismatch", **evidence)


def valid_sample(row):
    if type(row.get("ready")) is not bool:
        return False
    for side in SIDES:
        state = row.get(side)
        if not isinstance(state, dict) or any(type(state.get(k)) is not bool for k in ("ack", "sync")):
            return False
        if not all(unsigned(state.get(k)) for k in ("displays", "beats")):
            return False
        display = state.get("display")
        if state["displays"]:
            if not isinstance(display, dict) or not all(
                    unsigned(display.get(k)) for k in ("state", "context", "view", "focus")):
                return False
        elif display is not None or state["sync"]:
            return False
    return True


def read_rows(path, *, samples=False):
    rows = []
    try:
        with path.open("rb") as source:
            for number, line in enumerate(source, 1):
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    return [], f"invalid_json_line_{number}"
                if not isinstance(row, dict) or not unsigned(row.get("host_us")):
                    return [], f"invalid_record_line_{number}"
                if rows and (row["host_us"] < rows[-1]["host_us"]
                             or (samples and row["host_us"] == rows[-1]["host_us"])):
                    return [], f"invalid_time_line_{number}"
                if samples and not valid_sample(row):
                    return [], f"invalid_sample_line_{number}"
                rows.append(row)
    except FileNotFoundError:
        return [], "missing"
    except OSError as exc:
        return [], type(exc).__name__
    return rows, "ok" if rows else "empty"


def paired_context(row):
    """Home has different IDs. Navi, Audio and Phone use a common ID and focus on both sides."""
    mmi, cluster = (row[side]["display"] for side in SIDES)
    if mmi["state"] == cluster["state"] == 3:
        if mmi["context"] == cluster["context"] in (16, 32, 48) and mmi["focus"] == cluster["focus"] == 8:
            return mmi["context"]
        if (mmi["context"], cluster["context"]) == (176, 177) and mmi["focus"] == cluster["focus"] == 1:
            return 176
    return None


def sample_report(path, streams, acks, *, timeline=None, ack_times=None):
    rows, status = read_rows(path, samples=True)
    gaps, resets, observations = [], [], []
    comparison = {side: Counter() for side in SIDES}
    last = None
    previous = None
    updated = {}
    for row in rows:
        now = row["host_us"]
        gap = previous and now - previous["host_us"] >= STATUS_US
        reset = previous and (row.get("instance") != previous.get("instance") or any(
            (previous[s]["ack"] and not row[s]["ack"])
            or any(row[s][k] < previous[s][k] for k in ("displays", "beats"))
            or row[s].get("generation") != previous[s].get("generation") for s in SIDES))
        if gap:
            gaps.append(now)
        if reset:
            resets.append(now)
        if gap or reset:
            updated.clear()
        last = dict(host_us=now, ready=row["ready"])
        eligible = row["ready"]
        corroborated = True
        display_starts = []
        for side, stream in streams.items():
            state = row[side]
            last[side] = dict(state)
            match, msg = stream.sample_status(state)
            comparison[side][match] += 1
            eligible &= match not in ("unknown", "mismatch")
            if (not msg or not msg.covered(acks[side]) or not stream.ack
                    or stream.consecutive < state["beats"] or any(e["cleared_ack"] for e in stream.handshake)):
                corroborated = False
            elif ack_times is not None and not all(
                    ack_times[side].get(i, now) < now for i in range(msg.first, msg.last + 1)):
                corroborated = False
            if timeline and msg:
                first_us, end_us, _ = message_span(stream, msg, timeline)
                display_starts.append(first_us)
                eligible &= end_us < now and now - first_us < STATUS_US
            eligible &= state["ack"] and state["sync"] and state["beats"] >= 3
            for field, limit in (("displays", STATUS_US), ("beats", BEAT_US)):
                # The advancing counter was first seen *between* two samples.
                # Never date a byte from a TX offset or refresh on a repeated value.
                key = side, field
                if previous and not gap and not reset and state[field] > previous[side][field]:
                    updated[key] = previous["host_us"], now
                age = None
                if key in updated:
                    start, end = updated[key]
                    lower, upper = now - end, now - start
                    fresh = True if upper < limit else False if lower >= limit else None
                    age = dict(min_us=lower, max_us=upper, fresh=fresh)
                last[side][field + "_age"] = age
                eligible &= age is not None and age["fresh"] is True
        context = paired_context(row) if eligible and corroborated else None
        observations.append((now, eligible, context, *display_starts))
        previous = row
    report = dict(status=status, count=len(rows), ready_count=sum(r["ready"] for r in rows),
                  both_sync_count=sum(all(r[s]["sync"] for s in SIDES) for r in rows),
                  display_comparison={s: dict(counts) for s, counts in comparison.items()},
                  gap_end_us=gaps, discontinuities_us=resets, last=last)
    return report, observations


def response_subscription(rows, request, stop):
    """Find the unique retrieve at insert time and bound its remaining lifetime.

    KombiTrace increments the channel on connect. Old rows can still arrive
    after the new channel starts. Never resume the old channel or carry its
    subscription across a reconnect, even when request numbers repeat.
    """
    start = request["host_us"]
    channel = request["connection"]
    active = {}
    seen = False
    for row in rows:
        stamp = row["host_us"]
        if stop is not None and stamp >= stop:
            break
        same_instance = all(row.get(k) == request.get(k) for k in ("run", "instance"))
        connection = row.get("connection")
        if not (same_instance and unsigned(connection) and connection == channel):
            if stamp >= start:
                stop = stamp
                break
            if seen or (same_instance and unsigned(connection) and connection > channel):
                return dict(status="stale_connection"), stop
            continue
        seen = True
        number = row.get("requestId")
        hmi = row.get("direction") == "HMI"
        action = hmi and row.get("type") == "actionRequest"
        opens = (action and row.get("command") == "retrieve"
                 and row.get("path") == "/kombidisplayresponses")
        closes = ((hmi and row.get("type") == "abortRequest") or
                  (row.get("direction") == "P3853" and row.get("type") in ("actionCompleted", "actionError")))
        if not unsigned(number):
            if opens or closes:
                return dict(status="invalid_request_id"), stop
            continue
        if stamp >= start:
            if opens or (number in active and (action or closes)):
                stop = stamp
                break
        elif closes:
            active.pop(number, None)
        elif action and number in active:
            active[number] = None  # The same live ID was reused for a second action.
        elif opens:
            active[number] = stamp
    if not active:
        return dict(status="missing"), stop
    if len(active) != 1 or None in active.values() or request.get("requestId") in active:
        return dict(status="ambiguous"), stop
    number, opened = next(iter(active.items()))
    return dict(status="active", requestId=number, host_us=opened, window_end_us=stop), stop


def uncontested_insert(rows, request, receipt):
    """An action ID belongs to one open action on a channel, regardless of its path."""
    occupied = False
    for row in rows:
        if row["host_us"] > receipt["host_us"]:
            break
        if row is request or row is receipt or not all(
                row.get(k) == request.get(k) for k in ("run", "instance", "connection", "requestId")):
            continue
        if row["host_us"] >= request["host_us"]:
            return False
        # A previous use must have ended strictly before this insert.
        occupied = not ((row.get("direction") == "HMI" and row.get("type") == "abortRequest")
                        or (row.get("direction") == "P3853" and row.get("type") in ("actionError", "actionCompleted")))
    return not occupied


def display_observation(rows, start, stop, target):
    """Describe the two RUDI counters for one click, without inferring an FPK transition."""
    if not unsigned(target) or not unsigned(start) or not unsigned(stop) or start >= stop:
        return dict(status="invalid_window")
    requests = [r for r in rows if start <= r["host_us"] < stop and r.get("direction") == "HMI"
                and r.get("type") == "actionRequest" and r.get("path") == "/mmidisplayrequests"
                and r.get("command") == "insert"]
    if not requests:
        return dict(status="missing_request")
    request = requests[0]
    if (len(requests) != 1 or request.get("context") != target
            or not all(unsigned(request.get(k)) for k in ("context", "requestId", "connection", "sessionId"))):
        return dict(status="ambiguous_request")
    if any(r["host_us"] < start and r.get("direction") == "HMI" and r.get("type") == "actionRequest"
           and r.get("path") == "/mmidisplayrequests" and r.get("command") == "insert"
           and all(r.get(k) == request.get(k) for k in ("run", "instance", "connection", "sessionId"))
           for r in rows):
        return dict(status="ambiguous_request")
    subscription, until = response_subscription(rows, request, stop)
    if subscription["status"] != "active" or until != stop:
        return dict(status="uncertain_subscription")
    candidates = [r for r in rows if request["host_us"] < r["host_us"] < stop
                  and r.get("direction") == "P3853" and r.get("path") == "/kombidisplayresponses"
                  and r.get("type") == "actionResponse" and r.get("connection") == request["connection"]
                  and all(r.get(k) == request.get(k) for k in ("run", "instance"))]
    details = dict(sent=request["sessionId"], insert_us=request["host_us"], connection=request["connection"])
    if not candidates:
        return dict(status="missing_response", **details)
    reply = candidates[0]
    if (len(candidates) != 1 or not unsigned(reply.get("requestId"))
            or reply["requestId"] != subscription["requestId"]):
        return dict(status="ambiguous_response", **details)
    if (not unsigned(reply.get("statusCode")) or reply["statusCode"] != 200
            or not unsigned(reply.get("context")) or not unsigned(reply.get("sessionId"))):
        return dict(status="incomplete_response", **details)
    if reply["context"] not in ((176, 177) if target in (176, 177) else (target,)):
        return dict(status="context_mismatch", context=reply["context"], **details)
    receipts = [r for r in rows if request["host_us"] < r["host_us"] < stop
                and r.get("direction") == "P3853" and r.get("path") == "/mmidisplayrequests"
                and r.get("type") == "actionResponse" and unsigned(r.get("requestId"))
                and all(r.get(k) == request.get(k) for k in ("run", "instance", "connection", "requestId"))]
    if (len(receipts) != 1 or not unsigned(receipts[0].get("statusCode")) or receipts[0]["statusCode"] != 201
            or receipts[0]["host_us"] >= reply["host_us"]
            or not uncontested_insert(rows, request, receipts[0])):
        return dict(status="uncertain_insert", **details)
    return dict(status="observed", received=reply["sessionId"], context=reply["context"],
                response_us=reply["host_us"], **details)


def transition(observations, start, stop, response, target, *, since=None, confirm=None):
    """Only credit a change from a known, different state in this one command window."""
    previous = None
    change = None
    candidate = False
    for time, eligible, context, *display_starts in observations:
        if time < start:
            previous = context
            if since is not None and (not eligible or len(display_starts) != len(SIDES)
                                      or not all(since < t <= time and start - t < STATUS_US
                                                 for t in display_starts)):
                previous = None
        elif stop is not None and time >= stop:
            break
        elif candidate and context is not None and context != target:
            return None
        elif change:
            continue
        elif previous is None or previous == target or not eligible:
            break
        elif context == target:
            # A sample after the 200 may still describe earlier writes.
            if (time <= response or any(t <= response for t in display_starts)
                    or (since is not None and len(display_starts) != len(SIDES))):
                return None
            # A pending K can postpone confirmation, but cannot erase a reversal.
            candidate = True
            if confirm is not None and not confirm(time):
                continue
            change = dict(request_us=start, response_us=response, sample_us=time,
                          from_context=previous, to_context=target)
    return change


def observation_end(directory):
    """Keep historical excerpts usable, but never extend a recorded observation."""
    host = directory / "host.json"
    if not host.is_file():
        return None
    try:
        end, = [t for t, name in json.loads(host.read_bytes()) if name == "observation.end"]
        return end if unsigned(end) else 0
    except (OSError, ValueError, TypeError):
        return 0


def context_report(path, observations, *, events=None):
    rows, status = read_rows(path)
    end = observation_end(path.parent)
    inserts = [r for r in rows if r.get("direction") == "HMI" and r.get("command") == "insert"]
    requests = [r for r in inserts if r.get("path") == "/mmidisplayrequests"]
    fields = ("host_us", "connection", "requestId", "sessionId", "context", "viewsize", "focus", "state")
    statuses = [{k: r[k] for k in fields if k in r} for r in inserts if r.get("path") == "/mmidisplaystatuses"]
    results, changes = [], []
    for i, request in enumerate(requests):
        start = request["host_us"]
        stop = requests[i + 1]["host_us"] if i + 1 < len(requests) else None
        target = request.get("context")
        result = {k: request[k] for k in fields if k in request}
        results.append(result)
        if not all(unsigned(result.get(k)) for k in ("connection", "requestId", "sessionId", "context")):
            result["outcome"] = "invalid_request"
            continue
        if any(other is not request and (other["host_us"] == start or all(request.get(k) == other.get(k)
               for k in ("instance", "connection", "sessionId"))) for other in requests):
            result["outcome"] = "ambiguous_session"
            continue
        if end is not None and (stop is None or end < stop):
            stop = end
        subscription, until = response_subscription(rows, request, stop)
        result["retrieve"] = subscription
        # A late duplicate on the old connection still defeats uniqueness.
        # Never let the shorter subscription window hide that ambiguity.
        replies = [r for r in rows if start < r["host_us"] and (stop is None or r["host_us"] < stop)
                   and r.get("direction") == "P3853" and r.get("instance") == request.get("instance")
                   and r.get("run") == request.get("run")
                   and unsigned(r.get("connection")) and r["connection"] == result["connection"]]
        receipts = [r for r in replies if r.get("path") == "/mmidisplayrequests"
                    and r.get("type") == "actionResponse" and unsigned(r.get("requestId"))
                    and r["requestId"] == request["requestId"]]
        result["insert_201"] = any(unsigned(r.get("statusCode")) and r["statusCode"] == 201
                                   and (until is None or r["host_us"] < until) for r in receipts)
        candidates = [r for r in replies if r.get("path") == "/kombidisplayresponses"
                      and r.get("type") == "actionResponse"]
        responses = [r for r in candidates if unsigned(r.get("sessionId")) and r["sessionId"] == result["sessionId"]
                     and (until is None or r["host_us"] < until)]
        expected = (176, 177) if target in (176, 177) else (target,)
        candidate = candidates[0] if len(candidates) == 1 else None
        if candidate and ((until is not None and candidate["host_us"] >= until)
                          or not unsigned(candidate.get("requestId"))
                          or candidate["requestId"] != subscription.get("requestId")):
            candidate = None
        result["uart"] = exchange_report(events, request, until, candidate, expected)
        if len(responses) != 1:
            result["outcome"] = "ambiguous_response" if responses else "missing_response"
            continue
        reply = responses[0]
        result["response_request_id"] = reply.get("requestId")
        result["response_us"] = reply["host_us"]
        result["response_context"] = reply.get("context")
        result["status_code"] = reply.get("statusCode")
        if not unsigned(reply.get("context")) or not unsigned(reply.get("statusCode")):
            result["outcome"] = "incomplete_response"
        elif reply["statusCode"] != 200 or reply["context"] not in expected:
            result["outcome"] = "rejected"
        elif (candidate is not reply or result["uart"]["status"] != "matched" or request.get("type") != "actionRequest"
              or not isinstance(request.get("instance"), str) or not request["instance"]
              or request.get("run") != path.parent.name or not result["insert_201"]
              or len(receipts) != 1 or receipts[0]["host_us"] >= reply["host_us"]
              or not uncontested_insert(rows, request, receipts[0])):
            result["outcome"] = "unverified_response"
        else:
            result["outcome"] = "accepted"
            # Another UART selection can move both displays without an HMI insert.
            stop = min((e["first_us"] for e in events if e["first_us"] > reply["host_us"]
                        and e["subtype"] in (1, 9) and (until is None or e["first_us"] < until)), default=until)
            change = transition(observations, start, stop, reply["host_us"], expected[0],
                                since=subscription["host_us"])
            if change:
                changes.append(change)
    return dict(status=status, count=len(rows), status_inserts=statuses, requests=results), changes


def timed_acks(streams, acks, timeline):
    """Keep only complete K frames strictly between D and the next use of its sequence."""
    times = {side: {} for side in streams}
    counts = {}
    for side, source in streams.items():
        peer = streams["J285" if side == "P3853" else "P3853"]
        counts[side] = dict(packets=len(source.packets), prefix_known=acks[side] is not None)
        if acks[side] is None:
            continue
        tx, rx = timeline[source.file], timeline[peer.file]
        i = -1
        for offset, sqn in peer.acks:
            i = sqn if i < 0 else i + ((sqn - i) & 255)
            if i not in acks[side] or i in times[side]:
                continue
            end = peer.ack_ends.get(offset)
            if end is None or i >= len(source.packets):
                continue
            packet = source.packets[i]
            begin, finish, _ = byte_span(rx, offset, end)
            if byte_span(tx, packet.offset, packet.end)[1] >= begin:
                continue
            if i + 256 < len(source.packets):
                later = source.packets[i + 256]
                if finish >= byte_span(tx, later.offset, later.end)[0]:
                    continue
            times[side][i] = finish
        # A K for the next fragment is never counted as a K for this packet.
        following = sum(i not in acks[side] and len(packet.payload) == 32
                        and i+1 in times[side] and source.packets[i+1].continuation
                        for i, packet in enumerate(source.packets))
        counts[side].update(explicit=len(acks[side]), ordered=len(times[side]), continuation_only=following)
    return times, counts


def wire_context(streams, timeline, times, cut):
    """Read the last display on each wire, including updates between observer polls."""
    row = {}
    for side, stream in streams.items():
        for msg in reversed(stream.displays):
            begin, finish, _ = message_span(stream, msg, timeline)
            if begin > cut:
                continue
            if (finish >= cut or cut - begin >= STATUS_US or not msg.sync or not msg.admitted
                    or msg.generation != stream.generation
                    or any(times[side].get(i, cut) >= cut for i in range(msg.first, msg.last + 1))):
                return None
            row[side] = dict(display=msg.display())
            break
        else:
            return None
    return paired_context(row)


def is_last_mode(event):
    return (event["side"], event["id"], event["subtype"]) == ("J285", 0, 0)


def counter_successor(events, tx):
    """The two independent four-bit counters share the UART transaction byte."""
    last = {}
    for event in events:
        if event["line"] >= tx["line"]:
            break
        if is_last_mode(event):
            # A new display exchange must establish both counters again.
            last.clear()
            continue
        if ((event["side"] == "P3853" and event["id"] == 1 and event["subtype"] in (1, 4, 9))
                or (event["side"] == "J285" and event["id"] == 0 and event["subtype"] in (1, 4, 5))):
            last[event["side"]] = event
    if len(last) != 2 or any(not e["admitted"] or e["host_us"] >= tx["first_us"] for e in last.values()):
        return None
    return ((tx["tid"] & 15) == (last["P3853"]["tid"] & 15) % 15 + 1
            and tx["tid"] >> 4 == last["J285"]["tid"] >> 4)


def display_tid_report(directory, streams, acks, timeline, events, rudi, *, edges=False):
    """Check P3853's MMI transaction counter separately from the browser's session."""
    end = observation_end(directory)
    if not end or not timeline or events is None:
        return dict(status="incomplete_timing")
    times, counts = timed_acks(streams, acks, timeline)
    history = "fpk-edges.jsonl" if edges else "fpk-samples.jsonl"
    samples, obs = sample_report(directory / history, streams, acks,
                                 timeline=timeline, ack_times=times)
    rows, status = read_rows(directory / "rudi-browser.jsonl")
    if status != "ok" or samples["status"] != "ok":
        return dict(status="incomplete_inputs", rudi=status, samples=samples["status"], acks=counts)
    spans = {}
    for side, stream in streams.items():
        for _, msg in stream.transactions:
            key = side, stream.packets[msg.first].offset
            spans[key] = [times[side].get(i) for i in range(msg.first, msg.last + 1)]
    changes, records = [], []
    last_modes = [e for e in events if is_last_mode(e)]
    requests = rudi["requests"]
    for i, item in enumerate(requests):
        start = item["host_us"]
        stop = min(end, requests[i + 1]["host_us"]) if i + 1 < len(requests) else end
        target = item.get("context")
        uart = item.get("uart", {})
        chain = uart.get("events", [])
        row = dict(host_us=start, target=target, browser_session=item.get("sessionId"),
                   legacy_outcome=item["outcome"], uart_status=uart.get("status"), status="unverified")
        records.append(row)
        if not chain or not unsigned(target) or stop <= start:
            continue
        response = display_observation(rows, start, stop, target)
        row["response"] = response
        row["wire"] = [dict(line=e["line"], side=e["side"], mmi=e["tid"] & 15, j285=e["tid"] >> 4,
                            k_us=spans[e["side"], e["offset"]]) for e in chain]
        if response["status"] != "observed" or response.get("response_us") != uart.get("rudi_200_us"):
            row["status"] = "unverified_response"
            continue
        row["counter_successor"] = counter_successor(events, chain[0])
        row["counter_match"] = (row["counter_successor"] is True and response["received"] in range(1, 16)
                                and all(w["mmi"] == response["received"] for w in row["wire"]))
        if not row["counter_match"]:
            row["status"] = "counter_mismatch"
            continue
        if uart.get("status") not in ("matched", "session_mismatch"):
            row["status"] = "unverified_exchange"
            continue
        stamp = response["response_us"]
        if not all(t is not None and t < (chain[-1]["first_us"] if w["side"] == "P3853" else stamp)
                   for w in row["wire"] for t in w["k_us"]):
            row["status"] = "unverified_k_timing"
            continue
        request, = [r for r in rows if r["host_us"] == start and r.get("direction") == "HMI"
                    and r.get("path") == "/mmidisplayrequests" and r.get("command") == "insert"]
        if (request.get("run") != directory.name or not isinstance(request.get("instance"), str)
                or not request["instance"] or response["insert_us"] != start):
            row["status"] = "unverified_origin"
            continue
        stop = min((e["first_us"] for e in events if stamp < e["first_us"] < stop
                    and (e["subtype"] in (1, 9) or (e["side"], e["id"], e["subtype"]) == ("J285", 0, 5))),
                   default=stop)
        desired = 176 if target == 177 else target
        boundary = max((e["host_us"] for e in last_modes if e["first_us"] <= start), default=0)
        since = max(item["retrieve"]["host_us"], boundary)
        change = transition(obs, start, stop, stamp, desired, since=since,
                            confirm=lambda cut: wire_context(streams, timeline, times, cut) == desired)
        # Veto overlaps without shortening the existing contradiction window.
        if change and any(e["first_us"] <= change["sample_us"] and e["host_us"] >= start
                          for e in last_modes):
            change = None
        if change and wire_context(streams, timeline, times, start) != change["from_context"]:
            change = None
        row["status"] = "focus_observed" if change else "unverified_focus"
        if change:
            changes.append(change)
    return dict(status="diagnostic", acks=counts, requests=records, transitions=changes, samples=history,
                sample_count=len(obs), paired_samples=sum(x[2] is not None for x in obs), visibility=None)


def analyze(directory: Path, *, display_tid=False) -> dict:
    streams = {side: Stream(directory / name, display_id) for side, (name, display_id) in SIDES.items()}
    mmi, cluster = streams.values()
    acks = {"P3853": mmi.peer_acks(cluster), "J285": cluster.peer_acks(mmi)}
    timeline = {}
    bridge = bridge_report(directory, streams, timeline=timeline)
    samples, observations = sample_report(directory / "fpk-samples.jsonl", streams, acks, timeline=timeline)
    events = menu_events(streams, acks, timeline)
    rudi, changes = context_report(directory / "rudi-browser.jsonl", observations, events=events)
    uart = {s: stream.report(acks[s]) for s, stream in streams.items()}
    report = dict(uart=uart, uart_summary={s: uart_summary(s, stream, acks[s], timeline, samples, uart[s])
                                        for s, stream in streams.items()},
                heartbeat_pairs=heartbeat_pairs(streams, acks), samples=samples, rudi=rudi,
                confirmed_changes=changes, visibility=None,
                diagnostics=dict(tx={s: stream.diagnostics() for s, stream in streams.items()},
                                 j285_console=console_report(directory / "console"),
                                 bridge=bridge))
    if display_tid:
        report["display_tid"] = display_tid_report(directory, streams, acks, timeline, events, rudi)
        if (directory / "fpk-edges.jsonl").is_file():
            report["display_tid_edges"] = display_tid_report(directory, streams, acks, timeline,
                                                              events, rudi, edges=True)
    return report


class _AckView(NamedTuple):
    name: str
    data: bytes

    def read_bytes(self):
        return self.data


class _AckSpan(NamedTuple):
    offset: int
    first_us: int | None
    host_us: int | None
    line: int | None


class _AckTail:
    """Local channel segment, with offsets and times in the original TX."""

    def __init__(self, view, display_id, timeline):
        self.chunks = timeline.get(view.name)
        self.receipts = {}
        self.controls = []
        self.opens, self.replies = [], []
        self.ends = {}
        marker = bytes.fromhex("12 02 01 00 5e 2f")
        pos, start = 0, None
        early_zero = early_k = None
        for raw in view.data.split(b"\x7e"):
            end = pos + len(raw)
            frame = unframe(raw) if raw else None
            if pos and frame == marker:
                start = pos - 1
            if frame == RSTP_INIT:
                self.opens.append(self.span(pos, end))
            elif frame == RSTP_INIT_REPLY:
                self.replies.append(self.span(pos, end))
            elif frame and len(frame) >= 6 and frame[2] == 1:
                if frame[0] == 0x11:
                    self.ends[pos] = end
                    if early_k is None:
                        early_k = pos
                elif frame[0] == 0x10 and frame[3] == 0 and early_zero is None:
                    early_zero = pos
            pos = end + 1
        self.issues = []
        self.info = dict(bytes=len(view.data), marker=None, issues=self.issues)
        if start is None:
            self.issues.append("missing_channel_marker")
            return
        self.shift = start
        s = self.stream = Stream(_AckView(view.name, view.data[start:]), display_id)
        self.info.update(marker=start + 1, data_packets=len(s.packets), copies=s.copies,
                         sequence="".join(e["kind"][0].upper() for e in s.handshake))
        if early_zero is not None and early_zero < start:
            self.issues.append("prefix_sqn_zero")
        if early_k is not None and early_k < start:
            self.issues.append("prefix_k")
        if s.channel_controls != 1 or s.inits or s.init_replies or s.restarts:
            self.issues.append("possible_transport_restart")
        if s.invalid:
            self.issues.append("invalid_frame")
        self.issues.extend(k for k in s.errors if k != "missing_rstp_init" and k not in self.issues)

    def span(self, start, end):
        times = byte_span(self.chunks, start, end) if self.chunks else (None, None, None)
        return _AckSpan(start, *times)

    def packet_span(self, first, last):
        p = self.stream.packets
        return self.span(self.shift + p[first].offset, self.shift + p[last].end)

    def index_controls(self, peer):
        """One explicit K per packet. Do not repair a premature K with a later copy."""
        s = self.stream
        n = -1
        for offset, sqn in peer.stream.acks:
            n = sqn if n < 0 else n + ((sqn - n) & 255)
            if n >= len(s.packets):
                self.issues.append("k_out_of_range")
                return
            pos = peer.shift + offset
            receipt = peer.span(pos, peer.ends[pos])
            if self.chunks and self.packet_span(n, n).host_us >= receipt.first_us:
                self.issues.append("premature_k")
                return
            self.receipts.setdefault(n, receipt)
        if n >= 0 and len(s.packets) > n + 256:
            self.issues.append("ambiguous_k_wrap")
            return
        by_offset = {p.offset: i for i, p in enumerate(s.packets)}
        for event, end in s.control_spans:
            i = by_offset[event["offset"]]
            if s.packets[i].end != end:
                self.issues.append("split_control")
                return
            k = self.receipts.get(i)
            self.controls.append(dict(kind=event["kind"], ordinal=i, sqn=event["sqn"],
                                      **self.packet_span(i, i)._asdict(), k=k._asdict() if k else None))
        indices = {e["ordinal"] for e in self.controls}
        self.info.update(with_k=len(self.receipts), controls=self.controls, control_packets=len(indices),
                         control_packets_with_k=len(indices.intersection(self.receipts)))


def _ack_links(source, peer):
    """Count bijections I -> K(I) -> A -> K(A) without assigning a unique identity by fiat."""
    ii = [e for e in source.controls if e["kind"] == "init"]
    aa = [e for e in peer.controls if e["kind"] == "ack"]
    result = dict(initiatives=len(ii), opposite_acks=len(aa), assignments=None)
    if len(ii) != len(aa) or not ii or any(e["k"] is None for e in ii + aa):
        return result
    # In TX order both the initiatives and their extended K ordinals are
    # monotone. Each A can use a growing prefix of I, minus earlier matches.
    eligible, ways = 0, 1
    for used, ack in enumerate(aa):
        while eligible < len(ii):
            event = ii[eligible]
            k = event["k"]
            if (k["offset"] >= ack["offset"] or event["offset"] >= ack["k"]["offset"]
                    or (source.chunks and k["host_us"] >= ack["first_us"])):
                break
            eligible += 1
        ways *= max(0, eligible - used)
    result.update(assignments=ways, fifo_compatible=ways > 0)
    return result


class _AckMessage(NamedTuple):
    span: _AckSpan
    k: _AckSpan | None
    message: Message


def _ack_activity(tails, cut, stop):
    """Retroactively describe sampled instants, never readiness or continuity."""
    series, instants = {}, set()
    result = dict(status="missing_observation_end" if stop is None else "observed",
                  observation_end_us=stop, after_cut={}, contexts=[], fresh_instants=None)
    for side, tail in tails.items():
        s = tail.stream
        counts = result["after_cut"][side] = {}
        for key, messages in (("beats", s.heartbeats), ("displays", s.displays)):
            seq = series[side, key] = []
            for msg in messages:
                span = tail.packet_span(msg.first, msg.last)
                if span.first_us <= cut:
                    continue
                k = tail.receipts[msg.last] if msg.covered(tail.receipts) else None
                seq.append(_AckMessage(span, k, msg))
                if k and stop is not None and k.host_us < stop:
                    instants.add(k.host_us)
            counts[key] = dict(observed=len(seq), with_k=sum(bool(r.k) for r in seq))
        beats = series[side, "beats"]
        counts["beats"]["intervals_at_least_12s"] = sum(
            b.span.host_us - a.span.first_us >= BEAT_US for a, b in zip(beats, beats[1:]))
        synced = [r for r in series[side, "displays"] if r.message.sync]
        audio = [r for r in synced if r.message.value[:2] == b"\x03\x20" and r.message.display()["focus"] == 8]
        for key, rows in (("synced", synced), ("audio", audio)):
            counts[key] = dict(observed=len(rows), with_k=sum(bool(r.k) for r in rows))
    if stop is not None and stop <= cut:
        result["status"] = "no_observation_after_cut"
    if any(t.stream.repeated for t in tails.values()):
        result["status"] = "repeated_heartbeat"
    if result["status"] != "observed":
        return result

    def latest(side, now):
        # A newer message that has started, even if not yet complete or
        # acknowledged, prevents falling back to an older status or beat.
        def recent(key, limit):
            seq = series[side, key]
            i = bisect_right(seq, now, key=lambda r: r.span.first_us)
            return seq[max(0, i - limit):i]

        beats, status = recent("beats", 3), recent("displays", 1)
        if len(beats) != 3 or not status or not status[0].message.sync:
            return None
        if not all(r.k and r.k.host_us <= now for r in beats + status):
            return None
        d = status[0]
        if now - d.span.first_us >= STATUS_US or now - beats[-1].span.first_us >= BEAT_US:
            return None
        if any(b.span.host_us - a.span.first_us >= BEAT_US
               or (b.message.value[0] - a.message.value[0]) % 256 != 1 for a, b in zip(beats, beats[1:])):
            return None
        return dict(display=d.message.display(), line=d.span.line, k_line=d.k.line,
                    age_us=now - d.span.first_us, beats=[b.message.value[0] for b in beats],
                    beat_lines=[b.span.line for b in beats], beat_age_us=now - beats[-1].span.first_us)

    result.update(fresh_instants=0, sampled_instants=len(instants))
    previous = None
    for now in sorted(instants):
        rows = {side: latest(side, now) for side in tails}
        if all(rows.values()):
            result["fresh_instants"] += 1
            context = paired_context(rows)
            if context is not None and context != previous:
                result["contexts"].append(dict(context=context, host_us=now, sides=rows))
                previous = context
    return result


def _directional_group(views, timeline, stop, bridge_error=None):
    tails = {side: _AckTail(views[side], i, timeline) for side, (_, i) in SIDES.items()}
    m, j = tails.values()
    result = dict(status="indeterminate", clock="host_us" if timeline else "order_only",
                  sides={side: t.info for side, t in tails.items()}, activity=None)
    if bridge_error:
        result.update(reason=bridge_error, clock=None)
        return result
    if any(t.issues for t in tails.values()):
        issues = {i for t in tails.values() for i in t.issues}
        if issues <= {"missing_channel_marker", "missing_channel_data", "partial_message"}:
            result["status"] = "incomplete"
        result["reason"] = "invalid_segment"
        return result
    if timeline:
        result.update(rstp_j_inits=len(j.opens), rstp_m_replies=len(m.replies))
        if (not j.opens or len(j.opens) != len(m.replies)
                or any(i.host_us >= r.first_us for i, r in zip(j.opens, m.replies))
                or any(m.replies[-1].host_us >= t.packet_span(0, 0).first_us for t in tails.values())):
            result["reason"] = "uncertain_rstp_boundary"
            return result
    m.index_controls(j)
    j.index_controls(m)
    if m.issues or j.issues:
        result["reason"] = "invalid_transport_association"
        return result
    links = result["links"] = {"P3853": _ack_links(m, j), "J285": _ack_links(j, m)}
    ways = [v["assignments"] for v in links.values()]
    if 0 in ways or any(v["opposite_acks"] > v["initiatives"] for v in links.values()):
        result["reason"] = "incompatible_controls"
    elif None in ways:
        result.update(status="pending", reason="missing_controls_or_k")
    else:
        # Old captures lack an independent way to bind the two byte streams.
        # Compatible offsets alone cannot establish a shared session.
        result.update(status="candidate_group" if timeline else "order_only",
                      ambiguous=any(n > 1 for n in ways))
        if timeline:
            last = max((e["k"] for t in tails.values() for e in t.controls), key=lambda k: k["line"])
            result.update(cut_us=last["host_us"], cut_line=last["line"])
            result["activity"] = _ack_activity(tails, last["host_us"], stop)
    return result


def directional_ack(directory: Path) -> dict:
    """Optional E31 diagnostic on one closed run. Never feed this back into admission."""
    from datetime import datetime, timedelta

    if __package__:
        from . import retention
    else:
        import retention

    def read(name):
        with retention.reader(directory / name) as f:
            return f.read()

    def metadata(name):
        return json.loads(read(name + ".json"))

    def utc(record):
        stamp = datetime.fromisoformat(record["utc"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("Missing UTC offset")
        return stamp

    def reject(reason):
        return dict(status="indeterminate", reason=reason, activity=None)

    try:
        retention.check_run(directory)
        with retention.reader(directory / "totals.json") as f:
            if not f.read(1):
                return reject("missing_totals")
        experiment, run = metadata("experiment"), metadata("run")
        args, opts = experiment["args"], run["options"]
        if args["name"] != directory.name or opts["name"] != directory.name or opts["paired"] != "True":
            return reject("not_same_paired_run")
        with retention.reader(directory / "lifecycle.trace") as f:
            origin = int(f.readline().split()[1])
            f.seek(max(0, f.seek(0, 2) - 128))
            finish = int(f.read().splitlines()[-1].split()[1])
        host = metadata("host")
        launches = [t for t, name in host if name == "qemu.launch"]
        ends = [t for t, name in host if name == "observation.end"]
        if (len(launches) != 1 or len(ends) > 1 or launches[0] > origin
                or not all(unsigned(t) and launches[0] <= t <= finish for t, _ in host)
                or (ends and ends[0] < origin)):
            return reject("inconsistent_lifecycle")
        stop = ends[0] if ends else None
        views = {side: _AckView(name, read(name)) for side, (name, _) in SIDES.items()}
        # An attached run without timing evidence must never fall back to
        # the historical order-only format.
        if not args.get("attach") or args["attach"] == "None":
            if ("uart_delay_ms" in args or any((directory / f).exists()
                    for f in ("arm.json", "x86.json", "uart-bridge.json", "uart-timing.log"))):
                return reject("unbound_bridge")
            return _directional_group(views, {}, None)
        full = {side: Stream(views[side], i) for side, (_, i) in SIDES.items()}
        timeline = {}
        if not (directory / "uart-timing.log").exists():
            return _directional_group(views, {}, None, "missing_timing")
        with retention.reader(directory / "uart-bridge.json"), retention.reader(directory / "uart-timing.log"):
            bridge = bridge_report(directory, full, timeline=timeline)
            boot = metadata("uart-bridge").get("boot")
        if bridge["status"] != "ok" or not timeline:
            return _directional_group(views, {}, None, bridge.get("timing", bridge)["status"])
        arm, x86 = metadata("arm"), metadata("x86")
        # A persistent ARM boot may serve multiple launches. Bind the last
        # service sample to this run (its UTC label is rounded down to seconds).
        check = arm["check"]
        if not (args["attach"] == arm["boot"] == arm["status"]["boot"] == boot
                and check == arm["confirmations"][-1]
                and utc(experiment) <= utc(run) < utc(check) + timedelta(seconds=1)
                and arm["status"]["host_us"] <= check["start_us"] <= check["host_us"]
                <= arm["attached_us"] <= launches[0]
                <= x86["host_us"] <= bridge["accepted_us"] <= origin
                and bridge["connected_us"] <= finish
                and (stop is None or stop <= bridge["closed_us"])
                and bridge["delay_ms"] == int(args.get("uart_delay_ms", 0))):
            return reject("inconsistent_session")
        return _directional_group(views, timeline, stop)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            OverflowError, RecursionError) as error:
        return reject("invalid_archive:" + type(error).__name__)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path, metavar="DIRECTORY")
    parser.add_argument("--directional-ack", action="store_true",
                        help="Add E31 opposite ACK candidates from this closed run only")
    parser.add_argument("--display-tid", action="store_true",
                        help="Check Java transaction IDs and timed K frames separately from M11")
    args = parser.parse_args()
    report = analyze(args.directory, display_tid=args.display_tid)
    if args.directional_ack:
        report["directional_ack"] = directional_ack(args.directory)
    print(json.dumps(report, indent=2))
