#!/usr/bin/env python3
"""Record HOME native input buffers with optional InputRedirection transitions.

Addresses must be verified against HOME's current mappings. This is a diagnostic
for a specific console session, not a way to discover shared-memory layouts.
No PAD, BATCH, DRAG or memory-write commands are sent.
"""
import argparse
import json
from pathlib import Path
import struct
import time

from remote import MAX_LISTING_LINES, Conn, RemoteError, load_cfg


def decode_ring(data, kind):
    start = {"hid": 10, "ir": 6}[kind]
    if len(data) != 192:
        raise ValueError("Expected a 192-byte shared-memory snapshot")
    words = struct.unpack("<48I", data)
    index = words[4]
    ticks = [words[0] | words[1] << 32, words[2] | words[3] << 32]
    if index > 7 or any(t >= 1 << 63 or t == 0 for t in ticks):
        raise ValueError("Unexpected shared-memory header")
    entries = []
    for i in range(8):
        offset = start + i * 4
        x, y = struct.unpack("<hh", struct.pack("<I", words[offset + 3]))
        entries.append(dict(held=words[offset], pressed=words[offset + 1],
                            released=words[offset + 2], x=x, y=y))
    return dict(index=index, ticks=ticks, valid=index != 0 or ticks[0] != ticks[1],
                current=entries[index], entries=entries, raw=data.hex())


def parse_state(reply):
    return dict(field.split("=", 1) for field in reply.split()[1:])


def validate_mapping(conn, pid, addresses):
    conn.ok(f"MEMMAP {pid}")
    regions = []
    for _ in range(MAX_LISTING_LINES):
        line = conn.line()
        if line == ".":
            break
        fields = line.split()
        regions.append((int(fields[0], 16), int(fields[1], 16), fields[2], fields[3]))
    else:
        raise RemoteError("unterminated listing")
    for addr in addresses:
        if not any(start <= addr and addr + 192 <= start + size and
                   perms == "r--" and state == "6"
                   for start, size, perms, state in regions):
            raise ValueError(f"{addr:#x} is not in a read-only shared mapping")


def record(conn, out, *, pid, hid_address, ir_address, cycles=0,
           baseline=10, active=5, disabled=10, interval=.02, baseline_type="warm_session"):
    if conn.ok("APP") != "OK none":
        raise RuntimeError("Return to HOME before recording this diagnostic")
    validate_mapping(conn, pid, (hid_address, ir_address))
    state = parse_state(conn.ok("INPUTSTATE"))
    if any(state.get(k) != "0" for k in ("enabled", "hid_patch", "ir_patch")):
        raise RuntimeError("Diagnostic requires InputRedirection already disabled")
    # Validate both supplied addresses before enabling anything.
    for kind, addr in (("hid", hid_address), ("ir", ir_address)):
        decode_ring(conn.payload(f"MEMR {pid} {addr:x} 192", max_size=192), kind)

    phase = "baseline"
    changed = False
    start = time.monotonic()
    count = 0
    anomalous = False
    previous_tick = {}
    advancing = {"hid": False, "ir": False}

    def emit(event, **fields):
        row = dict(event=event, elapsed=time.monotonic()-start, **fields)
        out.write(json.dumps(row) + "\n")
        out.flush()

    def disabled_state(client):
        reply = client.ok("INPUTSTATE")
        fields = parse_state(reply)
        if any(fields.get(k) != "0" for k in ("enabled", "hid_patch", "ir_patch", "batch")):
            raise RuntimeError("Cleanup did not remove all input patches: " + reply)
        return reply

    def cleanup(reuse_conn=True):
        if reuse_conn:
            try:
                reply = conn.ok("INPUT OFF")
                diagnostic = disabled_state(conn)
                emit("cleanup", reply=reply, diagnostic=diagnostic)
                return diagnostic
            except Exception as exc:
                emit("cleanup_retry", error=str(exc))
        else:
            emit("cleanup_retry", error="reconnecting after connection error")
        conn.close(graceful=False)
        with Conn(load_cfg(), timeout=10) as fresh:
            reply = fresh.ok("INPUT OFF")
            diagnostic = disabled_state(fresh)
            emit("cleanup", reply=reply, diagnostic=diagnostic)
            return diagnostic

    def sample(seconds):
        nonlocal count, anomalous
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            rings = {}
            # IR first. Read the current index and all eight entries together.
            for kind, addr in (("ir", ir_address), ("hid", hid_address)):
                began = time.monotonic() - start
                ring = decode_ring(conn.payload(f"MEMR {pid} {addr:x} 192", max_size=192), kind)
                ring["request_started"] = began
                ring["received"] = time.monotonic() - start
                tick = ring["ticks"][0]
                if kind in previous_tick and ring["valid"]:
                    if tick < previous_tick[kind]:
                        raise RuntimeError(kind + " publication tick moved backwards")
                    advancing[kind] |= tick > previous_tick[kind]
                previous_tick[kind] = tick
                rings[kind] = ring
            emit("sample", phase=phase, **rings)
            count += 1
            unexpected = [dict(index=i, **entry)
                          for i, entry in enumerate(rings["ir"]["entries"])
                          if entry["held"] or abs(entry["x"]) >= 50 or abs(entry["y"]) >= 50]
            if rings["ir"]["valid"] and unexpected:
                if not anomalous:
                    emit("unexpected_input", phase=phase, ir=unexpected)
                    print(json.dumps(dict(phase=phase, ir=unexpected)), flush=True)
                anomalous = True
                # Preserve the passive baseline and avoid introducing more patches.
                # If already active, record the anomaly then remove the hooks.
                if phase.endswith("-on"):
                    return
            time.sleep(min(interval, max(0, end-time.monotonic())))

    info = conn.ok("INFO")
    emit("start", pid=pid, hid_address=hex(hid_address), ir_address=hex(ir_address),
         info=info, baseline_type=baseline_type,
         note="Sequential snapshots, not atomic. Timestamps show publication, not new physical reads.")
    failed = False
    conn_broken = False
    try:
        sample(baseline)
        if not all(advancing.values()):
            raise RuntimeError("Input buffers did not advance during baseline")
        for cycle in range(cycles):
            if anomalous:
                break
            phase = f"cycle-{cycle+1}-on"
            changed = True
            emit("command_start", command="INPUT ON", phase=phase)
            emit("command_end", command="INPUT ON", reply=conn.ok("INPUT ON"), phase=phase)
            diagnostic = conn.ok("INPUTSTATE")
            emit("active_state", phase=phase, diagnostic=diagnostic)
            fields = parse_state(diagnostic)
            if fields.get("enabled") != "1" or fields.get("hid_patch") != "1":
                raise RuntimeError("HID did not activate")
            if "hid_only=1" in info.split() and fields.get("ir_patch") != "0":
                raise RuntimeError("Unexpected IR patch during plain INPUT ON")
            sample(active)
            phase = f"cycle-{cycle+1}-off"
            emit("command_start", command="INPUT OFF", phase=phase)
            emit("command_end", command="INPUT OFF", reply=conn.ok("INPUT OFF"), phase=phase)
            sample(disabled)
            emit("disabled_state", phase=phase, diagnostic=disabled_state(conn))
    except (OSError, RemoteError):
        failed = True
        conn_broken = True
        raise
    except BaseException:
        failed = True
        raise
    finally:
        if changed:
            final_state = cleanup(reuse_conn=not conn_broken)
        elif not failed:
            final_state = disabled_state(conn)
    emit("complete", samples=count, unexpected_input=anomalous,
         diagnostic=final_state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--hid-address", type=lambda s: int(s, 0), required=True)
    parser.add_argument("--ir-address", type=lambda s: int(s, 0), required=True)
    parser.add_argument("--cycles", type=int, choices=range(0, 4), default=0,
                        help="0 is read-only. Each cycle enables then disables InputRedirection.")
    parser.add_argument("--baseline-type", choices=("warm_session", "cold_boot_user_confirmed"),
                        default="warm_session")
    parser.add_argument("--out", type=Path, required=True)
    opts = parser.parse_args()
    with opts.out.open("x") as out, Conn(load_cfg()) as conn:
        record(conn, out, pid=opts.pid, hid_address=opts.hid_address,
               ir_address=opts.ir_address, cycles=opts.cycles, baseline_type=opts.baseline_type)


if __name__ == "__main__":
    main()
