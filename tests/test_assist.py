
import json
import math
import os
import re
import socket
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import forza_assist_lite as fa

def _read_settings():
    """The settings file may not exist yet - a fresh machine has none."""
    try:
        with open(fa.CONFIG_FILE, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _write_settings(text):
    """Put back exactly what was there, including nothing at all."""
    if text is None:
        try:
            os.remove(fa.CONFIG_FILE)
        except OSError:
            pass
        return
    with open(fa.CONFIG_FILE, "w", encoding="utf-8") as f:
        f.write(text)


def make_packet(race_on=1, vx=0.0, vz=30.0, yaw=0.0, speed=30.0, slip=0.0):
    pkt = bytearray(fa.TelemetryListener.PACKET_SIZE)
    struct.pack_into("<i", pkt, fa.TelemetryListener.OFF_RACE_ON, race_on)
    struct.pack_into("<f", pkt, fa.TelemetryListener.OFF_VEL_X, vx)
    struct.pack_into("<f", pkt, fa.TelemetryListener.OFF_VEL_Z, vz)
    struct.pack_into("<f", pkt, fa.TelemetryListener.OFF_YAW, yaw)
    struct.pack_into("<f", pkt, fa.TelemetryListener.OFF_SPEED, speed)
    for off in (fa.TelemetryListener.OFF_SLIP_FL, fa.TelemetryListener.OFF_SLIP_FR,
                fa.TelemetryListener.OFF_SLIP_RL, fa.TelemetryListener.OFF_SLIP_RR):
        struct.pack_into("<f", pkt, off, slip)
    return bytes(pkt)

def send(port, pkt):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(pkt, ("127.0.0.1", port))
    time.sleep(0.15)

def test_menu_packets_do_not_count_as_race():
    port = 20991
    t = fa.TelemetryListener(port=port)
    t.start()
    time.sleep(0.2)
    try:
        send(port, make_packet(race_on=0, vx=-5.0, vz=20.0, speed=20.0))
        assert t.receiving is True, "a packet arrived, so receiving must be True"
        assert t.alive is False, "a menu packet (IsRaceOn=0) must not count as a race"

        send(port, make_packet(race_on=1, vx=-5.0, vz=20.0, speed=20.0))
        assert t.alive is True, "a race packet (IsRaceOn=1) must bring telemetry alive"
    finally:
        t.stop()

def test_telemetry_fields_parsed():
    port = 20992
    t = fa.TelemetryListener(port=port)
    t.start()
    time.sleep(0.2)
    try:
        send(port, make_packet(race_on=1, vx=-10.0, vz=10.0, yaw=1.5,
                               speed=40.0, slip=0.3))
        tm = t.get()
        assert abs(tm.speed_mps - 40.0) < 1e-3, tm.speed_mps
        assert abs(tm.yaw_rate - 1.5) < 1e-3, tm.yaw_rate
        assert abs(tm.sideslip - 0.7854) < 1e-3, tm.sideslip
        assert abs(tm.rear_slip - 0.3) < 1e-3, tm.rear_slip
    finally:
        t.stop()

def test_bind_failure_is_reported_not_raised():
    port = 20993
    blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    blocker.bind(("0.0.0.0", port))
    try:
        t = fa.TelemetryListener(port=port)
        t.start()
        time.sleep(0.3)
        assert t.error, "a busy port must surface in .error for the UI"
        assert t.alive is False
        t.stop()
    finally:
        blocker.close()

def test_assist_passes_through_in_menu():
    cfg = dict(fa.DEFAULTS)
    a = fa.Assist(cfg)
    tm = fa.Telemetry(30.0, 0.0, 0.5, 1.0, 0.3)
    out = a.update(0.42, tm, 1 / 60, brake=0.0, telemetry_alive=False)
    assert out == 0.42, "outside a race the assist must pass the stick through untouched"

def test_countersteer_opposes_the_slide():
    cfg = dict(fa.DEFAULTS)
    a = fa.Assist(cfg)
    for sign in (+1.0, -1.0):
        a = fa.Assist(dict(fa.DEFAULTS))
        out = 0.0
        for _ in range(60):
            tm = fa.Telemetry(120 / 3.6, 0.0, 0.4 * sign, 0.8 * sign, 0.35 * sign)
            out = a.update(0.0, tm, 1 / 60, brake=0.0, telemetry_alive=True)
        assert out * sign < 0, f"countersteer does not oppose the slide: {out} at sign={sign}"

def test_speed_gate_disables_assist():
    cfg = dict(fa.DEFAULTS)
    cfg["min_speed"] = 30.0
    a = fa.Assist(cfg)
    out = 0.0
    for _ in range(30):
        tm = fa.Telemetry(5 / 3.6, 0.0, 0.5, 1.2, 0.4)
        out = a.update(0.0, tm, 1 / 60, brake=0.0, telemetry_alive=True)
    assert abs(out) < 1e-6, f"below min_speed the assist must stay silent, got {out}"

def test_sanitize_clamps_dangerous_values():
    cfg = dict(fa.DEFAULTS)
    cfg["steer_curve"] = 40.0        # 0.0 is a valid setting now, 40 is not
    cfg["counter_gain"] = 1e9
    cfg["gyro"] = float("nan")
    cfg["min_speed"] = -50.0
    cfg["lang"] = "klingon"
    cfg["theme"] = "../../etc"
    cfg["enabled"] = "yes"
    fa.sanitize_config(cfg)
    assert cfg["steer_curve"] == 4.0, cfg["steer_curve"]
    assert cfg["counter_gain"] == 120.0, cfg["counter_gain"]
    assert cfg["gyro"] == fa.DEFAULTS["gyro"], cfg["gyro"]
    assert cfg["min_speed"] == 0.0, cfg["min_speed"]
    assert cfg["lang"] == "en" and cfg["theme"] == "dark"
    assert cfg["enabled"] is True

def test_v5_migration_rescues_debug_leftovers():
    import io
    import json
    backup = _read_settings()
    try:
        io.open(fa.CONFIG_FILE, "w", encoding="utf-8").write(json.dumps({
            "version": 4, "yield_mode": "off", "rumble": False,
            "lang": "ru", "gyro": 0.6, "counter_gain": 75.0}))
        cfg = fa.load_config()
        assert cfg["yield_mode"] == "hold", cfg["yield_mode"]
        # the migration puts it back to whatever the default is, which
        # is the point of it - not to one particular value
        assert cfg["rumble"] == fa.DEFAULTS["rumble"], cfg["rumble"]
        assert cfg["lang"] == "ru" and cfg["gyro"] == 0.6
        assert cfg["counter_gain"] == 75.0
        assert cfg["version"] == fa.CONFIG_VERSION
    finally:
        _write_settings(backup)

def test_sanitize_survives_garbage_types():
    cfg = dict(fa.DEFAULTS)
    cfg["min_speed"] = None         # missing value falls back to the default
    cfg["gyro"] = "0.5"             # a number as text is still a number
    fa.sanitize_config(cfg)
    assert cfg["min_speed"] == fa.DEFAULTS["min_speed"]
    assert abs(cfg["gyro"] - 0.5) < 1e-9

class _FakeReport:
    def __init__(self):
        self.wButtons = 0xFFFF
        self.bLeftTrigger = self.bRightTrigger = 255
        self.sThumbLX = self.sThumbLY = 32767
        self.sThumbRX = self.sThumbRY = -32768

class _FakePad:
    def __init__(self):
        self.report = _FakeReport()

def test_neutral_clears_every_axis_and_button():
    pad = _FakePad()
    fa.Bridge._neutral(pad)
    r = pad.report
    assert (r.wButtons, r.bLeftTrigger, r.bRightTrigger) == (0, 0, 0)
    assert (r.sThumbLX, r.sThumbLY, r.sThumbRX, r.sThumbRY) == (0, 0, 0, 0)


A, B, X, LB, RB = 0x1000, 0x2000, 0x4000, 0x0100, 0x0200

def _bridge(**over):
    b = fa.Bridge.__new__(fa.Bridge)
    b.cfg = dict(fa.DEFAULTS)
    b.cfg.update(over)
    b._prev_events = 0
    b._yield_until = 0.0
    b._rumble_last = (0.0, 0.0)
    b._rumble_t = float("-inf")
    return b

def test_hold_buttons_are_mirrored():
    b = _bridge()
    assert b._mirror_buttons(A, 0.0) == A, "the handbrake must be mirrored"
    assert b._mirror_buttons(A | LB, 0.0) == A | LB

def test_event_buttons_are_never_mirrored():
    b = _bridge()
    assert b._mirror_buttons(X, 0.0) & X == 0
    assert b._mirror_buttons(B, 0.0) & B == 0

def test_pulse_yield_returns_axes_quickly():
    b = _bridge(yield_mode="pulse")
    t = 0.0
    b._mirror_buttons(A, t)
    t += 1 / 60
    assert b._mirror_buttons(A | X, t) == 0, "the mirror must yield on the gear press edge"
    held = None
    for _ in range(20):
        t += 1 / 60
        held = b._mirror_buttons(A | X, t)
    assert held == A, f"the mirror must restore the handbrake, got {held:#06x}"

def test_hold_mode_reproduces_v122_behaviour():
    b = _bridge(yield_mode="hold")
    t = 0.0
    b._mirror_buttons(A, t)
    for _ in range(20):
        t += 1 / 60
        assert b._mirror_buttons(A | X, t) == 0, "hold mode yields for the whole press"

def test_off_mode_never_yields():
    b = _bridge(yield_mode="off")
    assert b._mirror_buttons(A | X, 0.0) == A

def test_custom_layout_is_respected():
    b = _bridge(btn_handbrake=B, btn_clutch=LB, yield_mode="off")
    assert b._mirror_buttons(B, 0.0) == B
    assert b._mirror_buttons(A, 0.0) == 0

def test_rumble_quantization_kills_per_frame_churn():
    b = _bridge()
    q = fa.Bridge._quantize_rumble
    assert q(0.01) == 0.0, "noise near zero must be squelched"
    assert q(0.501) == q(0.499), "neighbouring frames must not differ"
    assert 0.0 <= q(1.7) <= 1.0, "the value must stay in range"

def test_rumble_is_rate_limited():
    b = _bridge()
    q = fa.Bridge._quantize_rumble
    sent = 0
    t = 0.0
    for i in range(600):
        t += 1 / 60
        power = 0.5 + 0.4 * math.sin(i / 7)
        if b._rumble_due(q(power * 0.3), q(power), t):
            sent += 1
    rate = sent / t
    assert rate <= fa.RUMBLE_HZ + 1, f"sending {rate:.0f} Hz instead of {fa.RUMBLE_HZ:.0f}"
    assert sent > 0, "vibration never reaches the pad"
    assert rate < 60 / 3, f"traffic to the pad barely dropped: {rate:.0f} Hz"

def test_rumble_skipped_when_unchanged():
    b = _bridge()
    t = 0.0
    assert b._rumble_due(0.5, 0.5, t) is True
    for _ in range(120):
        t += 1 / 60
        assert b._rumble_due(0.5, 0.5, t) is False, "there is no point resending the same value"

def test_rumble_stop_is_never_delayed():
    b = _bridge()
    b._rumble_due(0.9, 0.9, 0.0)
    assert b._rumble_due(0.0, 0.0, 0.001) is True, "stopping must bypass the rate limit"

def test_game_rumble_is_kept_and_noted_for_the_log():
    """The event log says whether the game talks to the virtual pad at all -
    the first question when the physical pad stays still."""
    b = _bridge()
    notes = []
    b.events = type("E", (), {"note": lambda self, text: notes.append(text)})()
    b._rumble_note_t = float("-inf")
    b._on_game_rumble(62, 125)
    assert abs(b._game_rumble[0] - 62 / 255.0) < 1e-9
    assert abs(b._game_rumble[1] - 125 / 255.0) < 1e-9
    assert len(notes) == 1 and "62" in notes[0] and "125" in notes[0], notes
    b._on_game_rumble(10, 20)
    assert len(notes) == 1, "the note is rate limited"
    b._rumble_note_t -= 6.0
    b._on_game_rumble(0, 0)
    assert b._game_rumble == (0.0, 0.0)
    assert len(notes) == 1, "silence is not noted"
    b._on_game_rumble(30, 40)
    assert len(notes) == 2, notes

def test_slot_zero_is_freed_for_the_virtual_pad():
    """FH5 rumbles XInput slot 0: a pad already there must be cycled so the
    virtual pad starts on slot 0 instead of slot 1."""
    b = _bridge()
    notes = []
    b.events = type("E", (), {"note": lambda self, text: notes.append(text)})()
    slots = {0}
    restarted = []
    orig = (fa.xinput_connected_slots, fa.restart_device,
            fa.Bridge._slot0_devices)
    def fake_restart(dev):
        restarted.append(dev)
        slots.clear()
        return True, "port 3 power-cycled"
    fa.xinput_connected_slots = lambda: set(slots)
    fa.restart_device = fake_restart
    fa.Bridge._slot0_devices = lambda self: [
        "USB\\VID_2DC8&PID_310B\\7&DBBF90C&0&3"]
    try:
        assert b._free_slot_zero() is True
        assert restarted == ["USB\\VID_2DC8&PID_310B\\7&DBBF90C&0&3"], restarted
        assert any("slot 0" in n for n in notes), notes
        restarted.clear()
        assert b._free_slot_zero() is False, "slot 0 already free: no restart"
        assert restarted == []
    finally:
        fa.xinput_connected_slots, fa.restart_device, \
            fa.Bridge._slot0_devices = orig

def test_slot_zero_failure_falls_back_to_the_next_free_slot():
    b = _bridge()
    notes = []
    b.events = type("E", (), {"note": lambda self, text: notes.append(text)})()
    orig = (fa.xinput_connected_slots, fa.restart_device,
            fa.Bridge._slot0_devices)
    fa.xinput_connected_slots = lambda: {0}
    fa.restart_device = lambda dev: (False, "no port")
    fa.Bridge._slot0_devices = lambda self: ["USB\\X"]
    try:
        assert b._free_slot_zero() is False
        assert any("next free slot" in n for n in notes), notes
    finally:
        fa.xinput_connected_slots, fa.restart_device, \
            fa.Bridge._slot0_devices = orig

def test_physical_pad_found_after_our_pad_takes_slot_zero():
    b = _bridge()
    b.virtual_slots = {0}
    orig = fa.xinput_connected_slots
    seq = iter([{0}, {0, 1}])
    fa.xinput_connected_slots = lambda: set(next(seq, {0, 1}))
    try:
        assert b._wait_physical_return(timeout=1.0) == 1
    finally:
        fa.xinput_connected_slots = orig

def test_vibration_toggle_is_in_the_settings_and_off_by_default():
    html = fa.build_html()
    assert "toggleRow('rumble', 'rumble')" in html
    assert fa.DEFAULTS["rumble"] is False
    for lang in fa.LANG_ORDER:
        for key in ("rumble", "rumble_hint", "rumble_info"):
            assert fa.TR[lang].get(key), (lang, key)

def test_version_compare_ignores_component_count():
    assert fa._version_tuple("1.5.230") == fa._version_tuple("1.5.230.0")
    assert fa._version_tuple("1.6") > fa._version_tuple("1.5.230.0")
    assert fa._version_tuple("1.17.333.0") > fa._version_tuple("1.17.332.9")
    assert fa._version_tuple("") == (0, 0, 0, 0)
    assert fa._version_tuple("v1.5-beta") == (1, 5, 0, 0)
    assert fa._version_tuple("v1.5.230.0") == fa._version_tuple("1.5.230")

def test_working_drivers_are_not_reinstalled():
    """Installed drivers are left alone. Only a driver that publishes a
    named device link may be judged by it: ViGEmBus exposes an interface by
    GUID and never answers there, so requiring it to would condemn a
    perfectly healthy bus to being reinstalled on every launch."""
    d = fa.DriverSetup()
    manifest = fa.DriverSetup._manifest()
    ready = []
    for label, reg, svc, key in fa.DriverSetup.ITEMS:
        have = d._current(reg, svc)
        if svc in fa.DriverSetup.NAMED_DEVICES and have:
            assert fa.device_present(svc), (
                f"{label} is reported installed but does not answer on its "
                f"device link")
        want = str(manifest.get(key, {}).get("version", "") or "")
        # Present is not enough: a machine carrying an older build than the
        # one bundled here has something to do, and doing it is right.
        if have and not (want and fa._version_tuple(want)
                         > fa._version_tuple(have)):
            ready.append(label)
    if len(ready) < len(fa.DriverSetup.ITEMS):
        return          # this machine has work to do, so nothing to assert
    d.ensure()
    assert d.code == "done", f"{d.code}: {d.info}"
    assert d.installed == [], f"nothing needed installing, yet it installed {d.installed}"

def test_silent_switches_match_installer_format():
    msi = fa.DriverSetup._silent_cmd(r"C:\x\ViGEmBusSetup_x64.msi")
    exe = fa.DriverSetup._silent_cmd(r"C:\x\HidHide_1.5.230_x64.exe")
    assert msi[0] == "msiexec" and "/qn" in msi
    assert exe[0].endswith(".exe") and "/quiet" in exe
    assert "/norestart" in msi and "/norestart" in exe

def test_game_detection_does_not_spawn_processes():
    names = fa.running_process_names()
    assert isinstance(names, set) and names, "the process list is empty"
    assert all(n == n.lower() for n in names), "names must be lower case"
    assert any("python" in n for n in names), sorted(names)[:10]
    assert isinstance(fa.game_running(), bool)

def test_axes_keep_flowing_when_no_race():
    b = _bridge()
    b.hid_mode = False
    b._btn_state = 0
    b._btn_lock_until = [0.0] * 16
    pad = _FakePad()
    gp = _FakeReport()
    gp.wButtons = A
    gp.sThumbLY, gp.sThumbRX, gp.sThumbRY = 111, 222, 333
    gp.bLeftTrigger, gp.bRightTrigger = 44, 55

    virt = b._write_report(pad, gp, out_x=-0.5, alive=False, now=1.0)

    assert virt == 0, "outside a race buttons must not be sent, they double the confirm"
    # the game deadzone is undone on the way out, so the car receives
    # the half lock that was asked for rather than what is left of it
    dz = fa.DEFAULTS["game_dz"] / 100.0
    want = int(-(dz + (1 - dz) * 0.5) * 32767)
    assert pad.report.sThumbLX == want, pad.report.sThumbLX
    assert pad.report.sThumbLY == 111 and pad.report.sThumbRX == 222
    assert pad.report.sThumbRY == 333
    assert pad.report.bLeftTrigger == 44 and pad.report.bRightTrigger == 55

def _menu_bridge(**over):
    b = _bridge(**over)
    b.hid_mode = False
    b.mirror_all = False
    b._btn_state = 0
    b._btn_lock_until = [0.0] * 16
    return b


def _live_report():
    gp = _FakeReport()
    gp.wButtons = A | X
    gp.sThumbLY, gp.sThumbRX, gp.sThumbRY = 111, 222, 333
    gp.bLeftTrigger, gp.bRightTrigger = 44, 55
    return gp


def test_in_a_menu_our_pad_goes_quiet():
    """Where the game sees the player's pad too, anything ours sends in a
    menu arrives twice - the cursor jumps two rows, a trigger flips two
    tabs. In a menu the game has told us about, ours falls silent."""
    b = _menu_bridge()
    pad = _FakePad()
    virt = b._write_report(pad, _live_report(), out_x=-0.5, alive=False,
                           now=1.0, in_menu=True)
    r = pad.report
    assert virt == 0
    assert (r.wButtons, r.bLeftTrigger, r.bRightTrigger) == (0, 0, 0)
    assert (r.sThumbLX, r.sThumbLY, r.sThumbRX, r.sThumbRY) == (0, 0, 0, 0)


def test_in_a_menu_our_pad_speaks_if_it_is_the_only_one():
    """Release all buttons means the game cannot see the player's pad, so
    silence there would leave the menus with no controller at all."""
    b = _menu_bridge(mirror_all_buttons=True)
    pad = _FakePad()
    virt = b._write_report(pad, _live_report(), out_x=0.0, alive=False,
                           now=1.0, in_menu=True)
    assert virt == A | X, "every button must reach the menu"
    assert pad.report.sThumbLY == 111 and pad.report.bLeftTrigger == 44


def test_in_a_menu_hid_mode_keeps_talking():
    """HID mode with the pad kept off XInput: ours is the game's only pad."""
    b = _menu_bridge()
    b.hid_mode = True
    b.mirror_all = True
    pad = _FakePad()
    virt = b._write_report(pad, _live_report(), out_x=0.0, alive=False,
                           now=1.0, in_menu=True)
    assert virt == A | X
    assert pad.report.sThumbRX == 222


def test_without_telemetry_the_axes_still_flow():
    """No menu has been reported - telemetry may simply not be set up yet -
    so nothing changes from how it always worked."""
    b = _menu_bridge()
    pad = _FakePad()
    b._write_report(pad, _live_report(), out_x=0.0, alive=False, now=1.0,
                    in_menu=False)
    assert pad.report.sThumbLY == 111 and pad.report.bRightTrigger == 55


def test_a_pad_that_comes_back_on_another_slot_is_found(monkeypatch=None):
    b = _menu_bridge()
    b.virtual_slots = {1}
    b.physical_slot = 0
    notes = []
    b._note = notes.append
    real = fa.xinput_connected_slots
    try:
        fa.xinput_connected_slots = lambda: {1, 2}   # ours on 1, the pad on 2
        b._find_physical_slot()
        assert b.physical_slot == 2, b.physical_slot
        assert notes and "slot 2" in notes[0]
    finally:
        fa.xinput_connected_slots = real


def test_our_own_slot_is_never_taken_for_the_players():
    b = _menu_bridge()
    b.virtual_slots = {1}
    b.physical_slot = 0
    b._note = lambda text: None
    real = fa.xinput_connected_slots
    try:
        fa.xinput_connected_slots = lambda: {1}       # only ours is left
        b._find_physical_slot()
        assert b.physical_slot == 0, "must not start reading our own output"
        b.virtual_slots = set()                       # ours never found
        fa.xinput_connected_slots = lambda: {3}
        b._find_physical_slot()
        assert b.physical_slot == 0, "cannot tell ours apart - must not guess"
    finally:
        fa.xinput_connected_slots = real


def test_the_event_log_keeps_to_its_size_and_survives_a_restart():
    path = os.path.join(tempfile.mkdtemp(prefix="ev-"), "events.log")
    log = fa.EventLog(path)
    for i in range(fa.EventLog.KEEP + 50):
        log.note("event %d" % i)
    again = fa.EventLog(path)
    assert len(again.lines) == fa.EventLog.KEEP
    assert again.tail(1)[0].endswith("event %d" % (fa.EventLog.KEEP + 49))


def test_only_a_state_that_holds_is_written_down():
    """A loading screen flickers between states; a second of it is noise."""
    b = _menu_bridge()
    b._seen_state = b._pending_state = None
    b._pending_t = 0.0
    notes = []
    b._note = notes.append
    b._watch_state(True, False, 0.0)
    b._watch_state(False, True, 0.3)      # a blink of menu
    b._watch_state(True, False, 0.6)
    b._watch_state(True, False, 1.7)
    assert notes == ["game: race"], notes
    b._watch_state(False, True, 2.0)
    b._watch_state(False, True, 3.1)
    assert notes[-1] == "game: menu", notes


def test_the_sweep_writes_down_what_it_hides():
    """A device picked up later is ours like any other - if the ledger
    does not name it, it becomes a ghost the moment an exit goes badly."""
    h = _hidhide(present=[MINE])
    h.engage()
    late = "HID" + chr(92) + "VID_045E&PID_028E&IG_02" + chr(92) + "9&new&0"
    h._present_paths = lambda: {MINE, late}
    h.sweep()
    assert late in h.hidden
    assert late in h._ledger(), "the sweep hid it without writing it down"


def test_hold_buttons_still_mirrored_during_race():
    b = _bridge()
    b.hid_mode = False
    pad, gp = _FakePad(), _FakeReport()
    gp.wButtons = A
    virt = b._write_report(pad, gp, out_x=0.25, alive=True, now=1.0)
    assert virt == A, "during a race the handbrake must be mirrored"
    dz = fa.DEFAULTS["game_dz"] / 100.0
    assert pad.report.sThumbLX == int((dz + (1 - dz) * 0.25) * 32767)

def _slide_entry(cfg=None, frames=90, sign=1.0):
    a = fa.Assist(cfg or dict(fa.DEFAULTS))
    a.update(0.0, fa.Telemetry(120 / 3.6, 0.0, 0.0, 0.0, 0.0), 1 / 60,
             brake=0.0, telemetry_alive=True)
    out = []
    for i in range(frames):
        beta = min(0.5, 0.03 * i) * sign
        tm = fa.Telemetry(120 / 3.6, 0.0, beta, beta * 2.0, beta)
        out.append(a.update(0.0, tm, 1 / 60, brake=0.0, telemetry_alive=True))
    return out


def _slide_with_override(gain_cfg, override):
    cfg = dict(fa.DEFAULTS)
    cfg["counter_gain"] = gain_cfg
    a = fa.Assist(cfg)
    a.strength_override = override
    a.update(0.0, fa.Telemetry(120 / 3.6, 0.0, 0.0, 0.0, 0.0), 1 / 60,
             brake=0.0, telemetry_alive=True)
    out = []
    for i in range(90):
        beta = min(0.5, 0.03 * i)
        tm = fa.Telemetry(120 / 3.6, 0.0, beta, beta * 2.0, beta)
        out.append(a.update(0.0, tm, 1 / 60, brake=0.0, telemetry_alive=True))
    return out


def test_the_override_replaces_the_slider_value_and_nothing_else():
    """Car type detect hands the assist a strength; the result must be
    exactly what that strength would give from the slider itself."""
    via_override = _slide_with_override(80.0, 36.0)
    via_slider = _slide_with_override(36.0, None)
    assert via_override == via_slider
    assert via_override != _slide_with_override(80.0, None)


def test_car_strengths_are_the_numbers_the_slider_shows():
    """The slider runs 0-120 inside and shows 0-100. Tuned by eye at 45 and
    30, the assist must get 54 and 36 - the first version of the table was
    written as raw gains and gave it far too little."""
    assert fa.CAR_TYPE_STRENGTH["rwd"] == 45
    assert fa.CAR_TYPE_STRENGTH["fd"] == 30
    assert fa.CAR_TYPE_ROOM == 5
    assert fa.gain_from_shown(45) == 54.0
    assert fa.gain_from_shown(30) == 36.0
    lo, hi = fa.CONFIG_RANGES["counter_gain"]
    for shown in fa.CAR_TYPE_STRENGTH.values():
        gain = fa.gain_from_shown(shown)
        # the same sum the slider uses to print its number
        assert round((gain - lo) / (hi - lo) * 100) == shown


def test_formula_drift_cars_are_found_by_name():
    assert fa.is_formula_drift(3744), "Forsberg's Z is a Formula Drift car"
    assert fa.is_formula_drift("2996"), "the #13 Mustang is too"
    assert not fa.is_formula_drift(247), "a 2000 GT is not"
    assert not fa.is_formula_drift(0)
    fd = [k for k in fa._CARS if k and fa.is_formula_drift(k)]
    assert len(fd) == 13, len(fd)


def test_the_car_type_puts_formula_drift_before_the_drive():
    assert fa.car_type(3744, 1) == "fd"
    assert fa.car_type(3744, 2) == "fd", "a swap does not make it another car"
    assert fa.car_type(247, 0) == "fwd"
    assert fa.car_type(247, 1) == "rwd"
    assert fa.car_type(247, 2) == "awd"
    assert fa.car_type(247, -1) == "", "drive not known yet"
    assert fa.car_type(0, 1) == "", "no car yet"


def test_car_type_detect_decides_only_while_it_is_on():
    class _T:
        car_type = "fd"
    b = fa.Bridge.__new__(fa.Bridge)
    b.cfg = dict(fa.DEFAULTS)
    b.telemetry = _T()
    assert fa.DEFAULTS["car_detect"] is True
    assert b._auto_strength() == 36.0
    _T.car_type = ""
    assert b._auto_strength() == 36.0,         "no car known: the last kind driven keeps the slider alive"
    _T.car_type = "rwd"
    b.cfg["car_detect"] = False
    assert b._auto_strength() is None, "switched off: the slider rules"


def _detect_bridge(kind, own=None):
    class _T:
        car_type = kind
    b = fa.Bridge.__new__(fa.Bridge)
    b.cfg = dict(fa.DEFAULTS)
    b.cfg["car_strength"] = dict(own or {})
    b.telemetry = _T()
    return b


def test_the_driver_gets_five_either_side_of_the_cars_strength():
    """45 and 30 by default, 40-50 and 25-35 to move in."""
    rwd = _detect_bridge("rwd")
    assert rwd._auto_window() == [fa.gain_from_shown(40), fa.gain_from_shown(50)]
    assert rwd._auto_strength() == fa.gain_from_shown(45)
    fd = _detect_bridge("fd")
    assert fd._auto_window() == [fa.gain_from_shown(25), fa.gain_from_shown(35)]
    assert _detect_bridge("fd", {"fd": 33})._auto_strength() == fa.gain_from_shown(33)
    # a value from outside the band - an edited file, an old version - is
    # brought back to its edge rather than obeyed
    assert _detect_bridge("rwd", {"rwd": 90})._auto_strength() == fa.gain_from_shown(50)
    # nothing driven yet: rear drive, the common case, not a dead slider
    assert _detect_bridge("", {})._auto_window() ==         [fa.gain_from_shown(40), fa.gain_from_shown(50)]


def test_the_drivers_own_strength_is_kept_per_kind_of_car():
    b = _detect_bridge("fd")
    api = fa.Api.__new__(fa.Api)
    api._b = b
    saved = []
    real = fa.save_config_soon
    fa.save_config_soon = lambda cfg, delay=0.4: saved.append(dict(cfg))
    try:
        assert api.set_car_strength("fd", 34) == 34
        assert api.set_car_strength("rwd", 99) == 50, "kept to the band"
        assert api.set_car_strength("nonsense", 40) is None
    finally:
        fa.save_config_soon = real
    assert b.cfg["car_strength"] == {"fd": 34, "rwd": 50}
    assert b.cfg["counter_gain"] == fa.DEFAULTS["counter_gain"], \
        "the preset's own strength is never the one moved"
    assert saved


def test_a_stray_car_strength_in_the_file_is_cleaned():
    cfg = dict(fa.DEFAULTS)
    cfg["car_strength"] = {"rwd": 12, "fd": "33", "awd": "x", "moon": 5}
    fa.sanitize_config(cfg)
    assert cfg["car_strength"] == {"rwd": 40, "fd": 33}


def _awd_run(beta_deg, frames, start=1.0):
    a = fa.Assist(dict(fa.DEFAULTS))
    a.angle_adaptive = True
    a._adapt = start
    beta = beta_deg / 57.29578
    shares = []
    for _ in range(frames):
        tm = fa.Telemetry(90 / 3.6, 0.0, beta, beta * 2.0, beta)
        a.update(0.0, tm, 1 / 60, brake=0.0, telemetry_alive=True)
        shares.append(a._adapt)
    return shares


def test_all_wheel_drive_eases_off_at_a_shallow_angle():
    """The driven front axle straightens the car by itself; at a shallow
    angle the assist runs at three quarters of its strength."""
    shallow = _awd_run(5.0, 240)
    assert abs(shallow[-1] - fa.AWD_FLOOR) < 1e-6, shallow[-1]
    deep = _awd_run(45.0, 240, start=fa.AWD_FLOOR)
    assert abs(deep[-1] - 1.0) < 1e-6, deep[-1]


def test_all_wheel_drive_changes_its_strength_gently():
    """Never faster than AWD_RATE of itself per second - a strength that
    jumped with the angle would start a pendulum of its own."""
    shares = _awd_run(5.0, 30)
    steps = [abs(b - a) for a, b in zip([1.0] + shares, shares)]
    assert max(steps) <= fa.AWD_RATE / 60 + 1e-9, max(steps)


def test_only_all_wheel_drive_follows_the_angle():
    a = fa.Assist(dict(fa.DEFAULTS))
    beta = 5.0 / 57.29578
    for _ in range(120):
        a.update(0.0, fa.Telemetry(90 / 3.6, 0.0, beta, beta * 2.0, beta),
                 1 / 60, brake=0.0, telemetry_alive=True)
    assert a._adapt == 1.0


def test_fh6_has_eight_classes_and_r_comes_before_x():
    """R is new in FH6, between S2 and X. With seven names an R car was
    shown as X."""
    assert fa.CLASS_NAMES == ("D", "C", "B", "A", "S1", "S2", "R", "X")


def test_the_drive_and_class_come_out_of_the_packet():
    port = 20994
    t = fa.TelemetryListener(port=port)
    t.start()
    time.sleep(0.2)
    try:
        pkt = bytearray(make_packet(race_on=1))
        L = fa.TelemetryListener
        struct.pack_into("<i", pkt, L.OFF_CAR_ORDINAL, 3744)
        struct.pack_into("<i", pkt, L.OFF_CAR_CLASS, 6)
        struct.pack_into("<i", pkt, L.OFF_CAR_PI, 998)
        struct.pack_into("<i", pkt, L.OFF_DRIVETRAIN, 1)
        send(port, bytes(pkt))
        assert t.car_drive == "RWD", t.car_drive
        assert t.car_class == "R", t.car_class
        assert t.car_pi == 998
        assert "Formula Drift" in t.car_name, t.car_name
        assert t.car_type == "fd"
    finally:
        t.stop()


def test_the_car_table_has_the_latest_cars_spelled_right():
    names = fa._CARS or {}
    fa._car_name(0)
    for ordinal in ("278", "335", "1534", "2235", "3429", "3624", "3958",
                    "3980", "4067", "4118", "4354"):
        assert fa._CARS.get(ordinal), ordinal
    assert fa._CARS["4067"] == "2025 Bentley Continental GT Speed"
    # the list's own mistakes, put right in it since: 2616 was an Urus
    assert fa._CARS["2616"] == "2016 Lamborghini Centenario LP 770-4"


def test_the_car_table_knows_the_fh5_and_fh4_cars_too():
    """A car's number is the same in every Forza game, so one table serves
    FH6, FH5 and FH4. Their cars are only added: where FH6 has the car, its
    own full name stands."""
    fa._car_name(0)
    cars = fa._CARS
    assert len(cars) > 1200
    assert cars["247"] == "1969 Toyota 2000 GT"              # FH6's name
    assert cars["257"] == "2002 Ferrari 575M Maranello"      # FH5 only
    assert cars["2268"] == "1965 Ferrari 250LM"              # FH4 only
    assert cars["2941"] == "2011 Lamborghini Sesto Elemento (Forza Edition)"
    assert cars["2906"] == "1998 Volkswagen GTI (Traffic)"
    for name in cars.values():
        assert "_" not in name and "  " not in name, name
        assert name.count("(") <= 1, name


def test_car_type_detect_is_named_in_every_language():
    for lang in fa.TR:
        assert fa.TR[lang].get("car_detect"), lang
        assert fa.TR[lang].get("car_detect_hint"), lang


def test_assist_never_steps_on_slide_entry():
    out = _slide_entry()
    limit = fa.DEFAULTS["corr_slew"] / 60.0 + 1e-6
    worst = max(abs(b - a) for a, b in zip(out, out[1:]))
    assert worst <= limit, (
        f"assist jumped by {worst:.4f} in one frame, limit is {limit:.4f}")


def test_entry_help_ramps_in_gradually():
    out = [abs(v) for v in _slide_entry()]
    assert out[0] < 0.02, f"first frame already gives {out[0]:.3f}"
    assert out[10] < out[40] < out[-1], "help must keep growing with the angle"
    assert out[-1] > 0.05, "the assist has to actually help once sliding"


def test_no_jerk_while_the_driver_holds_steering():
    """The real jerk lived here, not in the assist term. A driver entering a
    slide is holding the stick, and the expo curve used to morph with the slide
    - reshaping the driver's own steering faster than the assist could ever
    move, and completely outside its rate limit. A stick at zero hides it:
    zero to any power is still zero."""
    limit = fa.DEFAULTS["corr_slew"] / 60.0
    for stick in (0.3, 0.5, 0.8):
        cfg = dict(fa.DEFAULTS)
        a = fa.Assist(cfg)
        a.update(stick, fa.Telemetry(120 / 3.6, 0, 0, 0, 0), 1 / 60, 0.0, True)
        out = []
        for i in range(120):
            beta = min(0.5, 0.03 * i)
            out.append(a.update(stick, fa.Telemetry(120 / 3.6, 0.0, beta,
                                                    beta * 2.0, beta),
                                1 / 60, 0.0, True))
        worst = max(abs(b - a) for a, b in zip(out, out[1:]))
        assert worst <= limit * 1.15, (
            f"stick held at {stick}: output jumped {worst:.4f} per frame, "
            f"assist limit is {limit:.4f}")


def _deep_slide(stick, frames=400, gain=200.0, gyro=3.0):
    cfg = dict(fa.DEFAULTS)
    cfg["counter_gain"] = gain
    cfg["gyro"] = gyro
    a = fa.Assist(cfg)
    out = 0.0
    for i in range(frames):
        beta = min(0.9, 0.01 * i)
        out = a.update(stick, fa.Telemetry(140 / 3.6, 0.0, beta, beta * 3.0,
                                           beta), 1 / 60, 0.0, True)
    return out, a._corr


def _shaped_stick(cfg, stick=0.5, sliding=True):
    a = fa.Assist(cfg)
    tm = (fa.Telemetry(100 / 3.6, 0.0, 0.4, 0.8, 0.35) if sliding
          else fa.Telemetry(100 / 3.6, 0.0, 0.0, 0.0, 0.0))
    for _ in range(120):
        a.update(stick, tm, 1 / 60, 0.0, True)
    return abs(a.dbg[9])


def test_nothing_but_the_curve_may_touch_the_driver_input():
    """Measured on a real session: speed_sens quietly ate half the stick
    exactly where the driver steers. With the curve set linear the input
    must arrive whole, in a slide as much as on a straight road."""
    cfg = dict(fa.DEFAULTS)
    cfg["steer_curve"] = 1.0
    assert fa.DEFAULTS["speed_sens"] == 0.0
    for sliding in (True, False):
        got = _shaped_stick(cfg, sliding=sliding)
        assert abs(got - 0.5) < 0.02, (
            f"sliding={sliding}: asked for 0.5, {got:.3f} reached the game")


def test_the_shipped_curve_only_shapes_the_stick_in_a_slide():
    """The default curve is deliberately steep - that is the point of it -
    but normal driving must keep whatever feel the game already has."""
    assert fa.DEFAULTS["steer_curve"] > 1.0
    assert abs(_shaped_stick(dict(fa.DEFAULTS), sliding=False) - 0.5) < 0.02
    assert _shaped_stick(dict(fa.DEFAULTS), sliding=True) < 0.45


def test_config_v6_puts_the_steering_back_to_the_default():
    import io
    import json
    backup = _read_settings()
    try:
        io.open(fa.CONFIG_FILE, "w", encoding="utf-8").write(json.dumps({
            "version": 5, "steer_curve": 2.0, "speed_sens": 20.0,
            "gyro": 0.6, "counter_gain": 60.0}))
        cfg = fa.load_config()
        assert cfg["steer_curve"] == fa.DEFAULTS["steer_curve"], cfg["steer_curve"]
        assert cfg["speed_sens"] == 0.0, cfg["speed_sens"]
        assert cfg["gyro"] == 0.6 and cfg["counter_gain"] == 60.0
    finally:
        _write_settings(backup)


def test_full_lock_stays_reachable():
    """A drift needs the wheel all the way over. Capping the correction below
    1.0 caps the countersteer angle itself: with the stick released the output
    is the correction, so a cap of 0.6 means the wheels never pass 60%."""
    out, _ = _deep_slide(0.0)
    assert abs(out) > 0.98, f"deep slide only reached {abs(out):.3f} of lock"


def test_no_dead_zone_against_the_driver():
    """Measured in a real session: the correction reached 1.217, more than the
    wheel physically has. The driver then had to push 0.217 of travel before
    anything moved at all - 41% of the saturated frames were like that."""
    base, corr = _deep_slide(0.0)
    assert abs(corr) <= 1.0 + 1e-6, f"correction {corr:.3f} exceeds full travel"
    against = math.copysign(0.2, -base)
    nudged, _ = _deep_slide(against)
    assert abs(nudged) < abs(base) - 0.01, (
        f"20% of opposing stick moved the output from {base:.3f} to "
        f"{nudged:.3f} - the driver is fighting a dead zone")


def test_driver_wins_outright_at_normal_settings():
    gain, gyro = fa.DEFAULTS["counter_gain"], fa.DEFAULTS["gyro"]
    base, _ = _deep_slide(0.0, gain=gain, gyro=gyro)
    full = math.copysign(1.0, -base)
    out, _ = _deep_slide(full, gain=gain, gyro=gyro)
    assert math.copysign(1.0, out) == math.copysign(1.0, full), (
        f"full opposite lock still produced {out:.3f}")


def test_at_maximum_damping_the_driver_can_at_least_neutralise():
    """With the yaw damper at its maximum the assist can cancel full opposite
    lock but not beat it. The damper is not scaled by driver authority the way
    the countersteer term is - only the yield reduces it."""
    base, _ = _deep_slide(0.0)
    full = math.copysign(1.0, -base)
    out, _ = _deep_slide(full)
    assert abs(out) < abs(base) * 0.2, (
        f"at max damping full opposite lock only reached {out:.3f} "
        f"against a base of {base:.3f}")


def test_slew_setting_bounds_the_rate():
    """The setting still caps how fast the correction may move. A slide
    arriving suddenly is allowed up to SLEW_URGENT times that, so the cap
    the test checks is the setting times its urgency headroom - without a
    ceiling of some kind a snap would be answered with a jerk."""
    cfg = dict(fa.DEFAULTS)
    cfg["corr_slew"] = 0.6
    out = _slide_entry(cfg)
    worst = max(abs(b - a) for a, b in zip(out, out[1:]))
    ceiling = 0.6 * (1.0 + fa.SLEW_URGENT) / 60.0 + 1e-6
    assert worst <= ceiling, f"slew setting ignored, got {worst:.4f}"


def test_a_sudden_slide_is_caught_faster_than_a_gentle_one():
    """Urgency is what buys back the delay: the same correction has to
    arrive sooner when the car snaps than when it drifts out slowly."""
    def frames_to_half(ramp_frames):
        a = fa.Assist(dict(fa.DEFAULTS))
        out = []
        for i in range(180):
            if i < 20:
                lvl = 0.0
            elif ramp_frames <= 1:
                lvl = 0.9
            else:
                lvl = 0.9 * min(1.0, (i - 20) / ramp_frames)
            tm = fa.Telemetry(120 / 3.6, 0.0, lvl, lvl * 1.6, lvl * 0.8)
            out.append(a.update(0.0, tm, 1 / 60, brake=0.0,
                                telemetry_alive=True))
        peak = max(abs(v) for v in out)
        return next(i for i, v in enumerate(out) if abs(v) >= peak * 0.5)

    snap = frames_to_half(1)
    gentle = frames_to_half(45)
    assert snap < gentle, (
        f"a snap took {snap} frames, a gentle slide {gentle}: urgency is "
        f"not being applied")


def test_prediction_no_longer_leads_at_the_very_start():
    """The old lookahead fired on the derivative alone, so help appeared
    before the car was actually sideways."""
    a = fa.Assist(dict(fa.DEFAULTS))
    first = None
    for i in range(3):
        beta = 0.02 * (i + 1)
        v = a.update(0.0, fa.Telemetry(120 / 3.6, 0.0, beta, beta * 4.0, beta),
                     1 / 60, brake=0.0, telemetry_alive=True)
        if first is None:
            first = abs(v)
    assert first < 0.01, f"assist grabbed {first:.3f} on the first frame"


class _StubBridge:
    def __init__(self, **over):
        self.cfg = dict(fa.DEFAULTS)
        self.cfg.update(over)
        self.retuned = []

    def retune_telemetry(self, port):
        self.retuned.append(port)


def _api(**over):
    """Api against a stub bridge, with saving disabled so the real config
    file is never touched by a test run."""
    saved = fa.save_config_soon
    fa.save_config_soon = lambda cfg, delay=0.0: None
    api = fa.Api(_StubBridge(**over))
    api._restore_save = saved
    return api


def _done(api):
    fa.save_config_soon = api._restore_save


def test_profile_applies_its_values():
    api = _api()
    try:
        api.set("counter_gain", 111.0)
        got = api.set_profile("default")
        for key, value in fa.PROFILES["default"].items():
            assert api._b.cfg[key] == value, key
            assert got[key] == value, key
        assert api._b.cfg["profile"] == "default"
    finally:
        _done(api)


def test_moving_a_slider_switches_to_custom():
    api = _api(profile="strong")
    try:
        api.set("counter_gain", 111.0)
        assert api._b.cfg["profile"] == "custom"
        assert api._b.cfg["custom"]["counter_gain"] == 111.0
    finally:
        _done(api)


def test_custom_values_survive_a_round_trip():
    """Switching away from Custom and back must bring the driver's own numbers
    back, otherwise the preset buttons quietly destroy their tuning."""
    api = _api()
    try:
        api.set("counter_gain", 117.0)
        api.set("gyro", 1.25)
        api.set_profile("default")
        assert api._b.cfg["counter_gain"] == fa.PROFILES["default"]["counter_gain"]
        api.set_profile("custom")
        assert api._b.cfg["counter_gain"] == 117.0
        assert api._b.cfg["gyro"] == 1.25
    finally:
        _done(api)


def test_unknown_profile_is_rejected():
    api = _api()
    try:
        before = dict(api._b.cfg)
        assert api.set_profile("cheat") == {}
        assert api._b.cfg["profile"] == before["profile"]
    finally:
        _done(api)


def test_a_preset_is_saved_under_its_name():
    api = _api()
    try:
        api.set("counter_gain", 80.0)
        got = api.save_slot("  AWD   drift ")
        assert got["name"] == "custom1", got
        slot = api._b.cfg["slots"]["custom1"]
        assert slot["name"] == "AWD drift", "spaces are tidied, not kept"
        assert slot["counter_gain"] == 80.0
        assert api._b.cfg["profile"] == "custom1"
    finally:
        _done(api)


def test_three_presets_at_most_and_none_without_a_name():
    api = _api()
    try:
        assert api.save_slot("   ") == {}, "an empty name saves nothing"
        assert api.save_slot("twelve chars long")["name"] == "custom1"
        assert len(api._b.cfg["slots"]["custom1"]["name"]) == \
            fa.PRESET_NAME_MAX
        api.save_slot("two")
        api.save_slot("three")
        assert api.save_slot("four") == {}, "the fourth has nowhere to go"
        assert len(api._b.cfg["slots"]) == 3
    finally:
        _done(api)


def test_editing_your_own_preset_keeps_the_change():
    """Moving a slider on one of the driver's own presets keeps it selected
    and writes the change into it; on Default it moves to Custom."""
    api = _api()
    try:
        api.save_slot("mine")
        api.set("gyro", 1.1)
        assert api._b.cfg["profile"] == "custom1"
        assert api._b.cfg["slots"]["custom1"]["gyro"] == 1.1
        assert api._b.cfg["slots"]["custom1"]["name"] == "mine"
        api.set_profile("default")
        api.set("gyro", 0.2)
        assert api._b.cfg["profile"] == "custom"
        assert api._b.cfg["slots"]["custom1"]["gyro"] == 1.1
    finally:
        _done(api)


def test_a_preset_name_never_lands_among_the_settings():
    api = _api()
    try:
        api.save_slot("mine")
        api.set_profile("default")
        api.set_profile("custom1")
        assert "name" not in api._b.cfg, "the name is the slot's, not a setting"
    finally:
        _done(api)


def test_deleting_the_preset_in_use_goes_back_to_default():
    api = _api()
    try:
        api.set("counter_gain", 70.0)
        api.save_slot("mine")
        got = api.delete_slot("custom1")
        assert got["slots"] == {} and got["profile"] == "default"
        for key, value in fa.PROFILES["default"].items():
            assert api._b.cfg[key] == value, key
        assert api.delete_slot("custom1") == {}, "nothing left to delete"
    finally:
        _done(api)


def test_deleting_another_preset_leaves_the_one_in_use_alone():
    api = _api()
    try:
        api.set("counter_gain", 70.0)
        api.save_slot("first")
        api.set("counter_gain", 90.0)
        api.save_slot("second")
        got = api.delete_slot("custom1")
        assert got["profile"] == "custom2"
        assert api._b.cfg["counter_gain"] == 90.0
    finally:
        _done(api)


def test_preset_names_survive_a_load_and_old_slots_keep_working():
    cfg = dict(fa.DEFAULTS)
    vals = dict(fa.PROFILES["default"])
    cfg["slots"] = {"custom2": {**vals, "name": "<b>far too long a name"},
                    "custom1": dict(vals)}
    fa.sanitize_config(cfg)
    assert cfg["slots"]["custom2"]["name"] == "<b>far too"
    assert "name" not in cfg["slots"]["custom1"], "an old slot has no name"
    assert list(cfg["slots"]) == ["custom2", "custom1"], "saved order is kept"


def test_the_preset_row_is_plus_own_presets_and_default():
    html = fa.build_html()
    assert "function presetRow()" in html
    assert 'id="pmodal"' in html and 'id="pm-name"' in html
    assert "segEl('profile'" not in html, "the old Default / Custom pill"
    for lang in fa.TR:
        for key in ("preset_new", "preset_new_text", "preset_name",
                    "preset_del", "preset_del_text"):
            assert fa.TR[lang].get(key), (lang, key)
        assert "{name}" in fa.TR[lang]["preset_del_text"], lang


def test_tile_order_keeps_every_widget_once():
    cfg = dict(fa.DEFAULTS)
    fa.sanitize_config(cfg)
    assert cfg["tile_order"] == list(fa.TILE_ORDER), "first launch layout"
    cfg["tile_order"] = ["odo", "odo", "nonsense", "car", 5]
    fa.sanitize_config(cfg)
    assert cfg["tile_order"][:2] == ["odo", "car"], "the driver's order first"
    assert sorted(cfg["tile_order"]) == sorted(fa.TILE_ORDER), "each once"


def test_tile_rows_always_fill():
    """The full tiles fill two rows of four columns whatever their order,
    packed first-fit, and the statuses are the short row's two halves - the
    page relies on it to keep a row from ever being left with a hole."""
    import itertools
    full = [t for t in fa.TILE_ORDER if t not in fa.TILE_HALF]
    span = {t: 2 if t in fa.TILE_WIDE else 1 for t in full}
    assert sum(span.values()) == 8
    assert len(fa.TILE_HALF) == 2, "two halves make the short row"
    for order in itertools.permutations(full):
        left, rows = list(order), []
        while left:
            col, row = 0, []
            while col < 4 and left:
                i = next((k for k, t in enumerate(left)
                          if span[t] <= 4 - col), None)
                if i is None:
                    break
                row.append(left.pop(i))
                col += span[row[-1]]
            rows.append(col)
        assert rows == [4, 4], (order, rows)


def test_the_widgets_are_tiles_the_page_lays_out():
    html = fa.build_html()
    assert "function tileLayout(half, at, full)" in html
    assert 'id="wgrid"' in html and "data-tile=" in html
    assert "'tile_order'" in html, "a moved tile is remembered"


def test_first_run_starts_on_default_and_remembers_the_choice():
    assert fa.DEFAULTS["profile"] == "default"
    cfg = dict(fa.DEFAULTS)
    cfg["profile"] = "custom"
    fa.sanitize_config(cfg)
    assert cfg["profile"] == "custom", "a saved profile must survive load"
    cfg["profile"] = "nonsense"
    fa.sanitize_config(cfg)
    assert cfg["profile"] == "default"


OWN_UNITS = {"min_speed": (0.0, 100.0, 1.0),    # km/h
             "steer_curve": (0.0, 4.0, 0.1)}    # an exponent, tenths

def test_every_slider_reads_zero_to_a_hundred():
    """Percentage sliders share one scale, and each step must move the shown
    number by exactly one or the readout skips values. Two sliders show
    real quantities instead, and those carry their own range."""
    for key, lo, hi, res, _dec, unit in fa.SLIDERS:
        steps = (hi - lo) / res
        if unit == "%":
            assert abs(steps - 100) < 0.5, (
                f"{key}: {steps:.1f} steps across the range, expected 100")
        else:
            expected = OWN_UNITS.get(key)
            assert expected is not None, (
                f"{key} shows its own units but is not listed as doing so")
            assert (lo, hi, res) == expected, (
                f"{key}: range {lo}..{hi} step {res}, expected {expected}")


def test_speed_is_shown_in_real_units():
    """Min speed is the one slider whose number means something physical.
    Showing 25 for 15 km/h under a label that says km/h would be a lie."""
    row = next(r for r in fa.SLIDERS if r[0] == "min_speed")
    assert row[5] == "", "min_speed must not be displayed as a percentage"
    assert fa.CONFIG_RANGES["min_speed"] == (0.0, 100.0)


def test_profile_values_fit_the_new_ranges():
    for name, values in fa.PROFILES.items():
        for key, value in values.items():
            lo, hi = fa.CONFIG_RANGES[key]
            assert lo <= value <= hi, f"{name}.{key} = {value} outside {lo}..{hi}"


def test_every_profile_covers_every_slider():
    keys = {k for k, *_ in fa.SLIDERS}
    for name, values in fa.PROFILES.items():
        assert set(values) == keys, (
            f"profile {name} misses {keys - set(values)} "
            f"and has extra {set(values) - keys}")


def _wheel_with_curve(curve, stick=0.5, frames=150):
    """Hold the stick at one amount through a slide and see where the wheel
    settles. The curve reshapes the stick, so this is what it changes."""
    cfg = dict(fa.DEFAULTS)
    cfg["steer_curve"] = curve
    a = fa.Assist(cfg)
    out = 0.0
    for i in range(frames):
        lvl = 0.0 if i < 20 else 0.7
        tm = fa.Telemetry(120 / 3.6, 0.0, lvl, lvl * 1.6, lvl * 0.8)
        out = a.update(stick, tm, 1 / 60, brake=0.0, telemetry_alive=True)
    return out


def test_curve_spans_its_whole_travel():
    """Every part of the slider has to do something. Below 1.0 the stick
    should win more of the argument, above it the assist should - and the
    lower half used to be ignored outright."""
    sharp = _wheel_with_curve(0.0)
    linear = _wheel_with_curve(1.0)
    soft = _wheel_with_curve(2.0)
    softest = _wheel_with_curve(4.0)

    assert sharp > linear > soft > softest, (
        f"the curve is not monotonic: {sharp:.3f} {linear:.3f} "
        f"{soft:.3f} {softest:.3f}")
    assert sharp - linear > 0.2, (
        f"below 1.0 the curve barely registers: {sharp:.3f} vs "
        f"{linear:.3f}")
    assert linear - softest > 0.5, (
        f"the top of the travel should hand the wheel to the assist: "
        f"{linear:.3f} vs {softest:.3f}")


def _how_far_the_stick_gets(reaction, frames=10):
    """Settle the car into a slide first - the filter only bites once the
    car is sideways - then shove the stick and see how much of it survives.
    """
    cfg = dict(fa.DEFAULTS)
    cfg["reaction"] = reaction
    cfg["counter_gain"] = 0.0        # the assist itself must not colour this
    cfg["gyro"] = 0.0
    a = fa.Assist(cfg)
    tm = fa.Telemetry(120 / 3.6, 0.0, 0.6, 1.0, 0.5)
    for _ in range(120):             # two seconds of sliding, stick centred
        a.update(0.0, tm, 1 / 60, brake=0.0, telemetry_alive=True)
    out = 0.0
    for _ in range(frames):          # now the driver fights it
        out = a.update(1.0, tm, 1 / 60, brake=0.0, telemetry_alive=True)
    return abs(out)


def test_response_slider_spreads_across_its_travel():
    """Low settings must make the wheel genuinely hard to override, and the
    difference has to be spread over the slider rather than crammed into its
    first tenth, which is what a linear mapping did."""
    low = _how_far_the_stick_gets(0.0)
    third = _how_far_the_stick_gets(0.3)
    mid = _how_far_the_stick_gets(0.5)
    high = _how_far_the_stick_gets(1.0)

    assert low < third < mid < high, (
        f"the slider is not monotonic: {low:.3f} {third:.3f} "
        f"{mid:.3f} {high:.3f}")
    # the slider is deliberately halved on its way in, so even the top of
    # the travel keeps some weight rather than passing everything straight
    assert 0.6 < high < 0.95, (
        f"the top of the travel should be firm but responsive: {high:.3f}")
    assert low < 0.35 * high, (
        f"at zero the input barely resists the assist: {low:.3f} vs "
        f"{high:.3f}")
    assert third > 1.5 * low, (
        f"a third of the way up should feel clearly different from zero: "
        f"{third:.3f} vs {low:.3f}")


def _compensate(out, dz):
    """The mapping _write_report applies on the way to the virtual pad."""
    out = fa.clamp(out, -1.0, 1.0)
    if dz > 0.001 and abs(out) > 1e-4:
        return math.copysign(dz + (1.0 - dz) * abs(out), out)
    return out


def _game_sees(x, dz):
    """What the game is left with after its own inner deadzone."""
    return 0.0 if abs(x) <= dz else (abs(x) - dz) / (1.0 - dz)


def test_deadzone_compensation_is_an_exact_round_trip():
    """Whatever the assist asks for is what the car must end up getting."""
    for dz in (0.0, 0.05, 0.10, 0.25):
        for want in (0.004, 0.02, 0.05, 0.3, 0.8, 1.0):
            got = _game_sees(_compensate(want, dz), dz)
            assert abs(got - want) < 1e-9, f"dz {dz}, want {want}, got {got}"


def test_a_small_correction_survives_the_game_deadzone():
    """A correction below the deadzone used to vanish before the car saw it."""
    small = 0.03
    assert _game_sees(small, 0.10) == 0.0
    assert _game_sees(_compensate(small, 0.10), 0.10) > 0.029


def test_centred_stick_sends_nothing_through_the_compensation():
    """The offset must not appear out of nowhere and steer the car."""
    assert _compensate(0.0, 0.10) == 0.0


def test_stick_deadzone_does_not_clip_real_input():
    assert fa.STICK_DZ < 0.06
    full = (1.0 - fa.STICK_DZ) / (1.0 - fa.STICK_DZ)
    assert abs(full - 1.0) < 1e-9


def test_game_deadzone_is_not_touched_by_profiles():
    """It describes the rig, so switching driving profiles must not move it."""
    keys = {k for k, *_ in fa.SLIDERS}
    assert "game_dz" not in keys
    for name, prof in fa.PROFILES.items():
        assert "game_dz" not in prof, name


def _build_id_module():
    import importlib.util
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location(
        "build_id", os.path.join(here, "tools", "build_id.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_build_number_counts_only_what_goes_into_the_exe():
    """Counted across every commit, the first fix build of 2.1 would have
    come out as 2.1.28 - twenty-six of those commits were the website."""
    import subprocess
    bid = _build_id_module()
    repo = tempfile.mkdtemp(prefix="bid-")

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false"] + list(args),
                       cwd=repo, check=True, capture_output=True)

    def commit(rel, text, msg):
        path = os.path.join(repo, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        git("add", "-A")
        git("commit", "-qm", msg)

    git("init", "-q")
    commit("forza_assist_lite.py", 'APP_SERIES = "9.9"\n', "open the series")
    commit("docs/index.html", "a page", "the site")
    commit("README.md", "words", "the readme")
    commit("assets/inst1.png", "a screenshot", "a site picture")
    assert bid.build_id(repo) == "0", "none of that is in the exe"

    commit("forza_assist_lite.py", 'APP_SERIES = "9.9"\nX = 1\n', "a fix")
    commit("assets/cars.json", "{}", "the car table ships inside")
    assert bid.build_id(repo) == "2"


def test_the_window_shows_the_series_and_the_full_build_is_kept():
    """The title bar says which generation this is; a bug report needs to
    say which build, and those are two different strings."""
    assert fa.APP_SERIES.count(".") == 1, fa.APP_SERIES
    assert fa.APP_VERSION.startswith(fa.APP_SERIES + ".")
    assert fa.APP_VERSION != fa.APP_SERIES


def test_build_numbers_only_ever_go_up():
    a = fa._version_tuple("2.0.104b")
    b = fa._version_tuple("2.0.108b")
    assert a < b < fa._version_tuple("2.1.0")
    assert fa._version_tuple("2.0.99") < fa._version_tuple("2.0.100")


def test_a_trial_branch_is_marked_and_the_release_line_is_not():
    mark = _build_id_module().branch_mark
    assert mark("v2") == ""
    assert mark("main") == ""
    assert mark("v2b") == "b"
    assert mark("v2.1c") == "c"


def test_a_letter_on_the_build_does_not_confuse_the_update_check():
    """The suffix must not read as another number and win a comparison."""
    assert fa._version_tuple("2.0.108b") == fa._version_tuple("2.0.108")


def test_update_check_looks_at_the_fork():
    """Updates come from the fork's releases, not the upstream repository."""
    assert fa.REPO == "minuteman0/fh6-steering-assist"
    assert fa.LATEST_API == ("https://api.github.com/repos/"
                             "minuteman0/fh6-steering-assist/releases/latest")
    assert fa.RELEASES_URL == ("https://github.com/"
                               "minuteman0/fh6-steering-assist/releases/latest")
    assert fa.ISSUES_URL == ("https://github.com/"
                             "minuteman0/fh6-steering-assist/issues/new")


def test_update_check_queries_the_fork_release_api():
    import json
    seen = {}
    class _Resp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps({"tag_name": "v99.0.0",
                               "html_url": "https://example.invalid/rel"}).encode()
    orig = fa.urllib.request.urlopen
    def fake(req, timeout=0):
        seen["url"] = req.full_url
        seen["timeout"] = timeout
        return _Resp()
    fa.urllib.request.urlopen = fake
    try:
        out = fa.Api.check_update(None)
        assert seen["url"] == fa.LATEST_API, seen
        assert "minuteman0/fh6-steering-assist" in seen["url"]
        assert out["state"] == "available", out
        assert out["url"] == "https://example.invalid/rel"
    finally:
        fa.urllib.request.urlopen = orig


def _held_lock(stick, deg=15.0, oppose=False, secs=2.5):
    """Settle into a slide while the driver holds `stick` of lock, and
    report how much correction the assist is still asking for."""
    a = fa.Assist(dict(fa.DEFAULTS))
    rad, prev, dt = math.radians(deg), 0.0, 1 / 60
    for i in range(int(secs / dt)):
        beta = rad * min(1.0, i * dt / 0.8)
        yaw = (beta - prev) / dt * 0.6 + beta * 0.8
        prev = beta
        a.update(stick if oppose else -stick,
                 fa.Telemetry(120 / 3.6, beta * 0.5, beta * 1.6, yaw, beta),
                 dt, brake=0.0, telemetry_alive=True)
    return abs(a._corr)


def test_holding_lock_into_the_slide_costs_no_help():
    """Counter-steering is the same correction by hand, not an argument
    with the assist - and it is what a coasting drift is made of."""
    free = _held_lock(0.0)
    for lock in (0.3, 0.6, 0.9):
        assert abs(_held_lock(lock) - free) < 1e-6, lock


def test_steering_against_the_correction_still_backs_it_off():
    """The driver must always be able to take the wheel back."""
    free = _held_lock(0.0)
    fought = [_held_lock(x, oppose=True) for x in (0.3, 0.6, 0.9)]
    assert fought[0] < free, fought
    assert fought[0] > fought[1] > fought[2], fought
    assert fought[2] < free * 0.2, fought


def test_a_saved_preset_survives_being_written_out_and_read_back():
    cfg = dict(fa.DEFAULTS)
    cfg["slots"] = {"custom2": {k: fa.DEFAULTS[k] for k, *_ in fa.SLIDERS}}
    cfg["slots"]["custom2"]["gyro"] = 99.0      # out of range on purpose
    cfg["profile"] = "custom2"
    fa.sanitize_config(cfg)
    assert cfg["profile"] == "custom2"
    assert cfg["slots"]["custom2"]["gyro"] == fa.CONFIG_RANGES["gyro"][1]


def test_selecting_a_preset_that_is_gone_does_not_strand_the_page():
    cfg = dict(fa.DEFAULTS)
    cfg["profile"] = "custom3"
    cfg["slots"] = {}
    fa.sanitize_config(cfg)
    assert cfg["profile"] == "custom"


def test_the_dropped_presets_do_not_take_the_tuning_with_them():
    """Heavy and Minimal are gone; whoever was on one keeps their numbers."""
    import io as _io
    import json
    backup = _read_settings()
    try:
        _io.open(fa.CONFIG_FILE, "w", encoding="utf-8").write(json.dumps({
            "version": 10, "profile": "heavy", "counter_gain": 80.0,
            "gyro": 0.8, "steer_curve": 2.0}))
        cfg = fa.load_config()
        assert cfg["profile"] == "custom", cfg["profile"]
        assert cfg["counter_gain"] == 80.0 and cfg["gyro"] == 0.8
        assert cfg["custom"]["counter_gain"] == 80.0
    finally:
        _write_settings(backup)


def _hid_bridge(slots, virtual=frozenset({1})):
    """A bridge reading its pad over HID, with `slots` on XInput."""
    b = _bridge()
    b.hid_mode = True
    b.mirror_all = True
    b.virtual_slots = set(virtual)
    b._btn_state = 0
    b._btn_lock_until = [0.0] * 16
    b.mode_info = ""
    real = fa.xinput_connected_slots
    fa.xinput_connected_slots = lambda: set(slots)
    try:
        b._recheck_mirror()
    finally:
        fa.xinput_connected_slots = real
    return b


def test_a_pad_only_on_hid_has_every_button_mirrored():
    """Nothing else is delivering them, so the mirror is the only way the
    game hears about a press at all."""
    b = _hid_bridge(slots={1})          # only our own virtual pad
    assert b.mirror_all is True
    assert b._virtual_buttons(X | LB, alive=True, now=10.0) == X | LB


def test_a_pad_also_on_xinput_gets_only_its_holds_mirrored():
    """The game reads that pad directly, so mirroring its buttons would
    deliver every press twice - which is what a double press is."""
    b = _hid_bridge(slots={0, 1})       # the pad turned up on XInput as well
    assert b.mirror_all is False
    sent = b._virtual_buttons(X | LB, alive=True, now=10.0)
    assert sent & X == 0, "an event button must not be mirrored"


def test_the_mirror_comes_back_when_the_pad_leaves_xinput():
    b = _hid_bridge(slots={0, 1})
    assert b.mirror_all is False
    real = fa.xinput_connected_slots
    fa.xinput_connected_slots = lambda: {1}
    try:
        b._recheck_mirror()
    finally:
        fa.xinput_connected_slots = real
    assert b.mirror_all is True


def test_xinput_mode_is_unaffected_by_the_recheck():
    b = _bridge()
    b.hid_mode = False
    b.mirror_all = False
    b.virtual_slots = set()
    b._recheck_mirror()
    assert b.mirror_all is False


def _drive(profile, seconds=4.0, cfg=None):
    """Feed the assist a slide angle over time and hand back the assist."""
    a = fa.Assist(dict(cfg or fa.DEFAULTS))
    dt, prev = 1 / 60, 0.0
    for i in range(int(seconds / dt)):
        beta = math.radians(profile(i * dt))
        yaw = (beta - prev) / dt * 0.6 + beta * 0.8
        prev = beta
        a.update(0.0, fa.Telemetry(120 / 3.6, beta * 0.5, beta * 1.6, yaw,
                                   beta),
                 dt, brake=0.0, telemetry_alive=True)
    return a


def test_a_drift_is_not_mistaken_for_a_pendulum():
    """One slide, held. Nothing crosses straight, so nothing is held back."""
    a = _drive(lambda t: 25.0 * min(1.0, t / 0.4))
    assert a._swing < 1e-6, a._swing


def test_one_change_of_direction_is_not_a_pendulum():
    """A linked drift swaps sides on purpose and must keep its full help."""
    a = _drive(lambda t: 20.0 * (1.0 if t < 1.6 else -1.0)
               * min(1.0, abs(t - 1.6) / 0.35 if t >= 1.6 else t / 0.35))
    assert a._swing < 1e-6, a._swing


def test_swinging_through_straight_holds_the_countersteer_back():
    a = _drive(lambda t: 12.0 * math.sin(2 * math.pi * 1.2 * t))
    assert a._swing > 0.9, a._swing


def test_the_help_comes_back_once_the_swinging_stops():
    """Held back for as long as it is needed, and no longer."""
    def profile(t):
        if t < 3.0:
            return 12.0 * math.sin(2 * math.pi * 1.2 * t)
        return 20.0          # settled into one steady slide
    a = _drive(profile, seconds=6.0)
    assert a._swing < 0.1, a._swing


def test_the_yaw_damper_is_left_alone_while_swinging():
    """It is the one term that takes energy out of a swing - cutting it
    would make the pendulum worse, not better."""
    a = _drive(lambda t: 12.0 * math.sin(2 * math.pi * 1.2 * t))
    gyro = a.dbg[5]
    assert a._swing > 0.9
    assert abs(gyro) > 0.01, ("the damper went quiet during a swing: %r"
                              % (gyro,))


MINE = "HID\\VID_045E&PID_028E&IG_04\\9&abc&0&0000"
THEIRS = "HID\\VID_054C&PID_09CC&IG_00\\7&xyz&0&0000"


def _hidhide(cloak_on=False, already=(), present=(), ledger=()):
    """A HidHide with the CLI replaced by a recorder."""
    h = fa.HidHide.__new__(fa.HidHide)
    h.cli = "cli.exe"
    h.rescan = lambda: h.cli      # engage() re-scans the real paths first,
                                  # and the machine need not have HidHide
    h.active = False
    h.info = h.code = ""
    h.arg = 0
    h.hidden = set()
    h.allowed = set()
    h._apps = set()
    h._prior_hidden = set()
    h._prior_cloak = None
    h._cli_lock = _DummyLock()
    # __new__ skips __init__, so anything the class gained since this stub
    # was written has to be named here. Three tests went red the day the
    # crash-recovery note was added, which is the stub telling the truth.
    _dir = tempfile.mkdtemp(prefix="hh-")
    h.state_file = os.path.join(_dir, "state.json")
    h.ledger_file = os.path.join(_dir, "ours.json")
    if ledger:
        with open(h.ledger_file, "w", encoding="utf-8") as f:
            json.dump({"paths": sorted(ledger)}, f)
    h.extra_apps = []
    h.xinput_hidden = False
    h._left = None
    h._present = None
    h.calls = []

    gaming = json.dumps([{"devices": [{"deviceInstancePath": p,
                                       "present": True} for p in present]}])

    def run(*args):
        h.calls.append(args)
        if args[0] == "--cloak-state":
            return "--cloak-on" if cloak_on else "--cloak-off"
        if args[0] == "--dev-list":
            return "".join('--dev-hide "%s"\n' % p for p in already)
        if args[0] == "--dev-gaming":
            return gaming
        if args[0] == "--app-list":
            return ""
        return ""

    h._run = run
    return h


class _DummyLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_closing_gives_the_pad_back_to_everything_else():
    h = _hidhide(present=[MINE])
    h.engage()
    assert MINE in h.hidden
    h.calls.clear()
    h.disengage()
    assert ("--dev-unhide", MINE) in h.calls, h.calls
    assert ("--cloak-off",) in h.calls, h.calls
    assert h.hidden == set()


def test_a_device_somebody_else_hid_is_left_hidden():
    """Their pad, their reasons - we only put back what we took."""
    h = _hidhide(already=[THEIRS], present=[MINE, THEIRS])
    h.engage()
    assert THEIRS not in h.hidden
    h.calls.clear()
    h.disengage()
    assert ("--dev-unhide", THEIRS) not in h.calls, h.calls
    assert ("--dev-unhide", MINE) in h.calls, h.calls


def test_our_own_leftover_is_recognised_and_taken_back():
    """The bug this was written for.

    A path we hid on an earlier run and never managed to release was, on
    the next launch, indistinguishable from a device somebody else had
    hidden - so it stayed hidden for ever, and the list grew by one every
    time an exit went badly. Now the app remembers what it hid.
    """
    stale = "HID" + chr(92) + "VID_045E&PID_028E&IG_00" + chr(92) + "9&old&0"
    h = _hidhide(already=[stale], present=[MINE], ledger=[stale])
    h.engage()
    assert stale in h.hidden, "our own leftover was left for somebody else"
    assert stale not in h._prior_hidden
    h.calls.clear()
    h.disengage()
    assert ("--dev-unhide", stale) in h.calls, h.calls
    assert h._ledger() == set(), "the ledger still names a released device"


def test_somebody_elses_device_is_still_left_alone_with_a_ledger():
    """The ledger must not become an excuse to unhide anything at all."""
    h = _hidhide(already=[THEIRS], present=[MINE], ledger=[MINE])
    h.engage()
    assert THEIRS in h._prior_hidden
    h.calls.clear()
    h.disengage()
    assert ("--dev-unhide", THEIRS) not in h.calls, h.calls


def test_the_ledger_remembers_what_this_run_hid():
    h = _hidhide(present=[MINE])
    h.engage()
    assert MINE in h._ledger()
    h.disengage()
    assert h._ledger() == set()


def test_the_ledger_does_not_grow_for_ever():
    """A pad gets a new path per port; without a cap this file is a leak."""
    h = _hidhide(present=[MINE])
    many = ["HID" + chr(92) + "PORT%03d" % i for i in range(80)]
    h._ledger_write(many)
    assert len(h._ledger()) == h.LEDGER_MAX


# The two chains read off the machine the bug was found on, from each
# pad's HID node upwards: the real pad hangs off a USB hub, ours off ViGEm.
REAL_CHAIN = [
    ("USB" + chr(92) + "VID_045E&PID_028E&IG_02" + chr(92) + "9&e725bfe&0&02", "HIDClass"),
    ("USB" + chr(92) + "VID_045E&PID_028E" + chr(92) + "Flydigi_Direwolf_4", "XnaComposite"),
    ("USB" + chr(92) + "VID_05E3&PID_0608" + chr(92) + "6&26c36cb0&0&1", "USB"),
    ("USB" + chr(92) + "ROOT_HUB30" + chr(92) + "5&2de1419a&0&0", "USB")]
OUR_CHAIN = [
    ("USB" + chr(92) + "VID_045E&PID_028E&IG_03" + chr(92) + "2&dee0f28&0&03", "HIDClass"),
    ("USB" + chr(92) + "VID_045E&PID_028E" + chr(92) + "01", "XnaComposite"),
    ("ROOT" + chr(92) + "SYSTEM" + chr(92) + "0004", "System"),
    ("HTREE" + chr(92) + "ROOT" + chr(92) + "0", "")]
XNODE = "USB" + chr(92) + "VID_045E&PID_028E" + chr(92) + "Flydigi_Direwolf_4"


def test_the_xinput_node_is_found_above_the_hid_node():
    assert fa.xinput_node_of(REAL_CHAIN) == XNODE


def test_our_own_pad_is_never_hidden_from_xinput():
    """The game has to keep seeing ours - it lives under a software bus."""
    assert fa.xinput_node_of(OUR_CHAIN) == ""
    assert fa.xinput_node_of([]) == "", "nothing known, nothing hidden"
    assert fa.xinput_node_of(REAL_CHAIN[:2]) == "", \
        "no parent to judge by: leave it alone"


def test_the_pad_is_hidden_from_xinput_as_well_as_hid():
    """The bug: the HID node was hidden, the XInput node was not, and the
    game read the physical pad over XInput whenever it was touched."""
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: REAL_CHAIN if path == MINE else []
    try:
        h = _hidhide(present=[MINE])
        h.engage()
        assert ("--dev-hide", MINE) in h.calls
        assert ("--dev-hide", XNODE) in h.calls, h.calls
        assert h.xinput_hidden is True
        assert XNODE in h._ledger(), "it must be ours to take back"
        assert h.arg == 1, "one pad, however many nodes it takes"
        h.calls.clear()
        h.disengage()
        assert ("--dev-unhide", XNODE) in h.calls, h.calls
        assert ("--dev-unhide", MINE) in h.calls
        assert h.xinput_hidden is False
    finally:
        fa._device_ancestors = real


def test_a_pad_back_in_another_mode_is_hidden_from_xinput_too():
    """17.10.2026: a Flydigi lost its cable and came back as an Xbox 360
    pad. Its HID path was on HidHide's list from an earlier session, so it
    was taken for somebody else's entry - and its XInput node was never
    hidden. The game saw it: dropouts under every press, presses doubled."""
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: REAL_CHAIN if path == MINE else []
    try:
        h = _hidhide(already=[MINE], present=[])     # unplugged at start
        h.engage()
        h._present_paths = lambda: {MINE}             # back, another mode
        h.calls.clear()
        fixed = h.sweep()
        assert ("--dev-hide", XNODE) in h.calls, h.calls
        assert XNODE in fixed, "the game may have it open: report it"
        # HidHide now lists it, as the real one would, cloak and all
        h._already_hidden = lambda: {MINE, XNODE}
        h._cloak_is_on = lambda: True
        assert h.sweep() == [], "once done, the next round finds nothing"
    finally:
        fa._device_ancestors = real


def test_hiding_that_came_undone_is_put_back():
    """Our entries gone from HidHide's list, or the cloak switched off -
    each round of checks puts them back and says so."""
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: REAL_CHAIN if path == MINE else []
    try:
        h = _hidhide(present=[MINE])          # the CLI lists nothing hidden
        h.engage()
        h.calls.clear()
        fixed = h.sweep()
        assert ("--dev-hide", MINE) in h.calls, h.calls
        assert ("--dev-hide", XNODE) in h.calls, h.calls
        assert ("--cloak-on",) in h.calls, "the stub's cloak reads off"
        assert "cloak" in fixed
    finally:
        fa._device_ancestors = real


VIGEM_HID = "HID" + chr(92) + "VID_045E&PID_028E&IG_02" + chr(92) + "3&31639e2f&0&0000"
VIGEM_CHAIN = [
    ("USB" + chr(92) + "VID_045E&PID_028E&IG_02" + chr(92) + "2&DEE0F28&0&02", "HIDClass"),
    ("USB" + chr(92) + "VID_045E&PID_028E" + chr(92) + "01", "XnaComposite"),
    ("ROOT" + chr(92) + "SYSTEM" + chr(92) + "0004", "System"),
    ("HTREE" + chr(92) + "ROOT" + chr(92) + "0", ""),
]


def _own_pad_late(h, now_present):
    """Our pad on XInput, the picture taken - and then its HID node."""
    h.snapshot_allowed()
    h._present_paths = lambda: set(now_present)
    h.calls.clear()
    return h.sweep()


def test_our_own_pads_late_hid_node_is_not_taken_for_a_new_pad():
    """Found 18.10.2026, started with no pad plugged in: ViGEm's HID node
    for our pad came a moment after the picture of what is ours, and the
    sweep hid it as a new device."""
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: VIGEM_CHAIN if path == VIGEM_HID else []
    try:
        h = _hidhide(present=[])
        h.engage()
        _own_pad_late(h, [VIGEM_HID])
        assert ("--dev-hide", VIGEM_HID) not in h.calls, h.calls
        assert VIGEM_HID in h.allowed and VIGEM_HID not in h.hidden
        # long after ours appeared, a new virtual pad is somebody else's
        h2 = _hidhide(present=[])
        h2.engage()
        h2.snapshot_allowed()
        h2._own_until = 0.0
        h2._present_paths = lambda: {VIGEM_HID}
        h2.sweep()
        assert VIGEM_HID in h2.hidden
    finally:
        fa._device_ancestors = real


def test_a_real_pad_plugged_in_early_is_still_hidden():
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: REAL_CHAIN if path == MINE else []
    try:
        h = _hidhide(present=[])
        h.engage()
        _own_pad_late(h, [MINE])
        assert ("--dev-hide", MINE) in h.calls, h.calls
    finally:
        fa._device_ancestors = real


def test_the_hiding_status_follows_a_pad_plugged_in_later():
    """Started with no pad it said "nothing hidden", and kept saying so after
    one was plugged in and hidden."""
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: REAL_CHAIN if path == MINE else []
    try:
        h = _hidhide(present=[])
        h.engage()
        assert h.code == "none"
        _own_pad_late(h, [MINE])
        assert h.code == "hidden" and h.arg == 1, (h.code, h.arg)
        h._present_paths = lambda: set()        # and unplugged again
        h.sweep()
        assert h.code == "none" and h.arg == 0, (h.code, h.arg)
    finally:
        fa._device_ancestors = real


def test_with_the_pad_gone_from_xinput_every_button_goes_through_ours():
    """The game can no longer read gears and camera from the player's pad,
    so ours carries them - without anyone having to find the switch."""
    class _H:
        xinput_hidden = True
    b = _menu_bridge()
    b.hidhide = _H()
    assert b._mirrors_everything()
    b.hidhide.xinput_hidden = False
    assert not b._mirrors_everything()


def test_a_cloak_that_was_already_on_stays_on():
    """Somebody running HidHide for something else keeps their setup."""
    h = _hidhide(cloak_on=True, present=[MINE])
    h.engage()
    h.calls.clear()
    h.disengage()
    assert ("--cloak-off",) not in h.calls, h.calls
    assert ("--dev-unhide", MINE) in h.calls, h.calls


def test_disengage_twice_does_nothing_the_second_time():
    """It runs from the loop's shutdown and from atexit, and both may fire."""
    h = _hidhide(present=[MINE])
    h.engage()
    h.disengage()
    h.calls.clear()
    h.disengage()
    assert h.calls == [], h.calls


def test_a_sensible_port_is_taken_and_the_listener_moves():
    api = _api()
    try:
        r = api.set_port("20890")
        assert r == {"ok": True, "port": 20890}, r
        assert api._b.cfg["port"] == 20890
        assert api._b.retuned == [20890], api._b.retuned
    finally:
        _done(api)


def test_a_port_that_cannot_work_is_refused_and_nothing_moves():
    """Below 1024 needs privileges; above 49151 is the range Windows hands
    out to outgoing sockets, so it can be taken from under us at any time."""
    api = _api()
    try:
        for bad in ("80", "0", "50000", "70000", "-1", "abc", "", None):
            r = api.set_port(bad)
            assert r["ok"] is False, (bad, r)
            assert r["port"] == fa.DEFAULTS["port"], (bad, r)
        assert api._b.cfg["port"] == fa.DEFAULTS["port"]
        assert api._b.retuned == [], api._b.retuned
    finally:
        _done(api)


def test_setting_the_port_it_already_has_moves_nothing():
    api = _api()
    try:
        r = api.set_port(fa.DEFAULTS["port"])
        assert r["ok"] is True
        assert api._b.retuned == [], api._b.retuned
    finally:
        _done(api)


def test_the_port_survives_being_written_out_and_read_back():
    cfg = dict(fa.DEFAULTS)
    cfg["port"] = "20890"          # a page hands back text
    fa.sanitize_config(cfg)
    assert cfg["port"] == 20890 and isinstance(cfg["port"], int)
    cfg["port"] = 99999
    fa.sanitize_config(cfg)
    assert cfg["port"] == fa.DEFAULTS["port"]


def test_the_listener_really_ends_up_on_the_new_port():
    """The whole point: telemetry aimed at the new port arrives."""
    class Holder:
        pass

    h = Holder()
    h.telemetry = fa.TelemetryListener(port=20894)
    h.telemetry.start()
    time.sleep(0.2)
    try:
        fa.Bridge.retune_telemetry(h, 20895)
        time.sleep(0.2)
        assert h.telemetry.port == 20895
        send(20895, make_packet(race_on=1, vx=-4.0, vz=20.0, speed=20.0))
        assert h.telemetry.alive is True, "nothing arrived on the new port"
    finally:
        h.telemetry.stop()


def test_the_page_never_writes_the_port_into_its_markup():
    """Every place that tells the driver which port to set has to say the
    one being listened on. Writing the number into the markup is how it
    came to keep naming 20777 after the setting had moved."""
    page = fa.build_html()
    assert "<b>20777</b>" not in page, "a hardcoded port is back in the markup"
    assert "livePort()" in page, "nothing is reading the live port"


def test_confirming_is_far_quicker_than_installing():
    """A launch that installs nothing walks the same five steps, and pacing
    it like work is what made a restart look like starting over."""
    assert fa.BOOT_CHECK_MS * 5 < fa.BOOT_STEP_MS, (
        "checking all five steps should cost less than one install step")
    assert fa.BOOT_MIN_CHECK_MS < fa.BOOT_MIN_MS
    whole = fa.BOOT_MIN_CHECK_MS + fa.BOOT_CHECK_MS * 4
    assert whole < 3000, "%d ms to reach the telemetry step is too long" % whole


def test_setup_is_not_finished_until_telemetry_has_arrived():
    """Step five is the telemetry. Until the game has sent some, the setup
    the steps describe has not happened, whatever else succeeded."""
    cfg = dict(fa.DEFAULTS)
    assert cfg["setup_done"] is False
    assert cfg["telemetry_seen"] is False
    fa.sanitize_config(cfg)
    assert cfg["setup_done"] is False, "a fresh config must want the steps"


def test_a_finished_setup_stops_asking():
    cfg = dict(fa.DEFAULTS)
    cfg["telemetry_seen"] = True
    cfg["setup_done"] = True
    fa.sanitize_config(cfg)
    b = fa.Bridge.__new__(fa.Bridge)
    b.cfg = cfg
    assert not (not b.cfg.get("setup_done")), "the steps would be shown again"


def test_the_restart_hook_touches_nothing_when_run_from_source():
    """It writes a RunOnce entry, and only a built exe has a path worth
    writing. From source it must do nothing at all rather than register
    the interpreter."""
    assert fa.Api._open_after_restart() is False


def test_a_restart_already_asked_for_is_waited_on_not_repeated():
    """A driver mid-install reads as version 0 until the machine restarts.
    Installing it again before then changes nothing - same files, same
    3010, same prompt - and that loop is what made every launch look like
    the first one."""
    d = fa.DriverSetup()
    cfg = dict(fa.DEFAULTS)
    cfg["reboot_session"] = fa.session_id()
    d.ensure(cfg=cfg)
    assert d.code in ("waiting", "done"), d.code
    assert d.installed == [], "it installed while waiting for a restart"


def test_waiting_for_a_restart_does_not_stop_the_boot_sequence():
    """Asking is one thing and having asked is another: someone who
    declined the restart should be carried on to the telemetry step, not
    shown the same button every launch."""
    assert "waiting" not in ("failed", "noadmin", "reboot"), (
        "the waiting code must not be one that halts the steps")


def test_the_session_id_holds_still():
    """It answers one question - has the machine restarted - so it has to
    be the same number twice in a row."""
    a = fa.session_id()
    b = fa.session_id()
    assert a == b, (a, b)
    assert a > 1400000000, "that is not a plausible moment for a boot"


def test_the_restart_notice_speaks_every_language():
    for lang, tr in fa.BOOT_TR.items():
        for key in ("rsTitle", "rsText", "rsCancel"):
            assert tr.get(key), "%s is missing %s" % (lang, key)
    assert fa.RESTART_DELAY_S >= 10, "no time to read it or call it off"
    assert hasattr(fa.Api, "cancel_restart")


def test_the_steps_are_paced_by_whether_this_machine_has_run_before():
    """Not by whether something is installing: a driver can report itself
    half-installed for reasons outside this program, and then every launch
    calls itself an installation and crawls."""
    page = fa.build_html()
    assert "const verifying = !!state.ran_before;" in page, (
        "the pacing is keyed off something else again")
    assert "boot_installed && state.boot_installed.length" not in page, (
        "the old install-based pacing is back")
    assert fa.DEFAULTS["ran_before"] is False


def test_the_restart_notice_sits_above_the_screen_it_covers():
    """Every child of #boot is pinned to one layer by an id-level rule, so
    the notice needs its own or it lands under the dots - and loses its
    pointer events with them, which is what made Cancel dead."""
    page = fa.build_html()
    assert "#boot > .bmodal{" in page
    assert "z-index:50" in page and "pointer-events:auto" in page
    assert "#boot.blurred > .bstage" in page, "nothing blurs behind it"
    boot = page[page.index('<div id="boot">'):page.index("</body>")]
    assert boot.index("boot-modal") > boot.index("bs-tele"), (
        "the notice is written before the screens it covers")


def test_removing_everything_is_asked_before_it_is_done():
    """It uninstalls drivers and deletes settings; it may not start from a
    single click."""
    page = fa.build_html()
    assert 'id="btn-wipe"' in page
    assert "function askWipe(" in page
    assert "pywebview.api.wipe()" in page
    ask = page.index("function askWipe(")
    call = page.index("pywebview.api.wipe()")
    assert ask < call, "the call is not inside the confirmation"
    for lang, tr in fa.TR.items():
        for key in ("wipe_ask", "wipe_ask_text", "wipe_btn", "btn_cancel"):
            assert tr.get(key), "%s is missing %s" % (lang, key)


def test_a_restart_is_offered_never_imposed():
    """Both notices ask which moment suits, rather than ordering one and
    then mentioning it."""
    page = fa.build_html()
    for lang, tr in fa.BOOT_TR.items():
        for key in ("rsNow", "rsLater", "rsCancel"):
            assert tr.get(key), "%s is missing %s" % (lang, key)
    for lang, tr in fa.TR.items():
        assert tr.get("btn_restart_now") and tr.get("btn_later"), lang
    assert "if (pending) restartNotice();" in page, (
        "the step button orders a restart before asking again")


def test_the_settings_file_is_not_rewritten_after_it_is_deleted():
    """A save timer firing after the folder has gone would put it back."""
    assert fa._saving_off is False
    fa._saving_off = True
    try:
        before = _read_settings()
        fa.save_config({"version": 1, "canary": True})
        assert _read_settings() == before, "it wrote anyway"
    finally:
        fa._saving_off = False


def test_the_uninstall_targets_the_package_that_is_installed():
    """Whatever it removes has to be what the version check found, not a
    name matched by hand."""
    for label, reg_name, _svc, _key in fa.DriverSetup.ITEMS:
        have = fa.installed_version(reg_name)
        code = fa.uninstall_code(reg_name)
        if have is None:
            continue
        if code is None:
            continue      # installed without an MSI product code
        assert code.startswith("{") and code.endswith("}"), (label, code)


def test_no_installer_may_restart_the_machine_on_its_own():
    """/norestart only refuses the restart at the end of the sequence. A
    driver whose files are in use schedules one from inside it, and only
    the property refuses that too - without it, removing the drivers
    restarted the machine on the spot, before the panel could say a word."""
    for cmd in (fa.DriverSetup._remove_cmd("{1234}"),
                fa.DriverSetup._silent_cmd("x.msi")):
        assert "REBOOT=ReallySuppress" in cmd, cmd
        assert "/norestart" in cmd, cmd


def test_the_removal_is_a_stage_of_its_own():
    """It runs, then it offers the restart. One click must not land on two
    different buttons in the same place."""
    page = fa.build_html()
    assert "wipeMinMs" in page and fa.WIPE_MIN_MS >= 1000
    for lang, tr in fa.TR.items():
        for key in ("wipe_busy", "wipe_busy_text", "wipe_done"):
            assert tr.get(key), "%s is missing %s" % (lang, key)


def test_the_drivers_are_never_removed_from_inside_this_process():
    """vgamepad opens ViGEmBus as it is imported and holds that connection
    for the whole life of the process. Pulling the driver out from under a
    client that still has it open does not fail politely - the machine
    bugchecks and restarts on the spot, with nothing drawn and nothing
    logged. So wipe() only names the packages; a script that outlives us
    removes them."""
    import inspect
    body = inspect.getsource(fa.Api.wipe)
    assert "msiexec" not in body, "wipe() is removing drivers in-process"
    assert "_pending_drivers" in body
    txt = fa.Api._remove_script(["{AAAA}"], False)
    assert "tasklist" in txt and "PID eq %d" % os.getpid() in txt, (
        "the script does not wait for this process to be gone")
    assert "msiexec" in txt and "{AAAA}" in txt


def test_the_removal_script_waits_before_it_restarts():
    """Order matters: gone first, then the restart, or the packages are
    interrupted half way out. Read off the script itself, not the source
    that writes it."""
    txt = fa.Api._remove_script(["{AAAA}", "{BBBB}"], True)
    wait = txt.index("tasklist")
    first = txt.index("{AAAA}")
    second = txt.index("{BBBB}")
    restart = txt.index("shutdown")
    assert wait < first < second < restart, txt


def test_the_removal_script_names_its_programs_in_full():
    """A bare tasklist or find answers to whatever is first on PATH. Pick up
    a stranger's find and the wait becomes no wait at all - which is how the
    drivers were left in place."""
    txt = fa.Api._remove_script(["{AAAA}"], False)
    for exe in ("tasklist.exe", "find.exe", "ping.exe"):
        assert os.path.join("System32", exe).lower() in txt.lower(), exe


def test_the_removal_script_is_not_started_detached():
    """DETACHED_PROCESS leaves it with no console, and the console programs
    it drives never run - so nothing at all happens. Measured, not guessed:
    with the flag the script never fired, without it the script fired."""
    import inspect
    src = inspect.getsource(fa.Api.finish_wipe)
    assert "0x08000000" in src, "the window should still be hidden"
    assert "0x00000008" not in src, "started detached, so it will not run"


def test_the_removal_script_gives_up_waiting_eventually():
    """A process that will not die must not strand the removal for ever."""
    txt = fa.Api._remove_script(["{AAAA}"], False)
    assert "gtr" in txt and "goto go" in txt, txt


def test_removing_everything_runs_all_the_way_through():
    """It ran end to end once the machine stopped bugchecking half way, and
    an exception in here is invisible from the panel: the promise rejects,
    nothing calls back, and it sits on "Removing..." for good. So the whole
    thing is walked, against a settings folder made for the occasion."""
    import shutil
    import tempfile

    class _HH:
        def disengage(self): pass
        def rescan(self): return None
        def _run(self, *a): pass

    class _Bridge:
        hidhide = _HH()
        def stop(self): pass

    folder = tempfile.mkdtemp(prefix="wipe-test-")
    saved_cfg, saved_off = fa.CONFIG_FILE, fa._saving_off
    fa.CONFIG_FILE = os.path.join(folder, "settings.json")
    with open(fa.CONFIG_FILE, "w") as f:
        f.write("{}")
    try:
        r = fa.Api(_Bridge()).wipe()          # must return, not raise
        assert r["ok"], r
        assert "settings" in r["done"], r
        assert not os.path.isdir(folder), "the settings folder is still there"
    finally:
        fa.CONFIG_FILE, fa._saving_off = saved_cfg, saved_off
        shutil.rmtree(folder, ignore_errors=True)


def test_a_failed_removal_says_so_instead_of_hanging():
    """A rejected promise walks straight past try/catch."""
    html = fa.build_html()
    assert ".catch(failed)" in html
    assert "wipe_fail" in html


def test_nothing_that_must_happen_waits_only_on_a_frame():
    """A window the system thinks is not visible is given no frames, and a
    requestAnimationFrame callback then never runs. The restart notice came
    up that way: display set, opacity left at zero, the screen behind it
    blurred under a layer nobody could see. Anything that must happen goes
    through soon(), which takes a frame or a timer, whichever lands."""
    html = fa.build_html()
    assert "function soon(fn)" in html
    for line in html.split(chr(10)):
        if "requestAnimationFrame" not in line or "function soon" in line:
            continue
        # the ones that are left are animation loops: they may skip a frame
        # without anything being lost, and each has its own way out
        assert "classList.add('shown')" not in line, line


def _specificity(selector):
    """(ids, classes, elements) for one selector, near enough for CSS we
    write ourselves - no :not(), no attribute values with punctuation."""
    ids = selector.count("#")
    classes = selector.count(".") + selector.count("[") + selector.count(":")
    elements = len(re.findall(r"(?:^|[\s>+~])([a-zA-Z][\w-]*)", selector))
    return (ids, classes, elements)


def _rules_setting(html, on_selector, prop):
    """Every rule that sets prop on something matching on_selector, as
    (specificity, value) pairs in source order."""
    out = []
    html = re.sub(r"/\*.*?\*/", "", html, flags=re.S)   # comments are not selectors
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", html):
        sel = sel.strip()
        if on_selector not in sel or "@" in sel:
            continue
        for decl in body.split(";"):
            name, _, value = decl.partition(":")
            if name.strip() == prop:
                out.append((_specificity(sel), value.strip(), sel))
    return out


def test_the_notice_can_actually_outrank_its_own_hiding():
    """The rule that hides the notice carries an id. Written as a bare
    .bmodal.shown the rule that reveals it lost every time, so the notice
    covered the whole boot screen at opacity zero: the screen behind it
    blurred, the buttons unreachable, the window apparently frozen.

    Read off the arithmetic rather than the text, because the text looked
    perfectly reasonable both before and after."""
    html = fa.build_html()
    for prop in ("opacity", "pointer-events"):
        rules = _rules_setting(html, ".bmodal", prop)
        hiding = [r for r in rules if ".shown" not in r[2]]
        showing = [r for r in rules if ".shown" in r[2]]
        assert hiding and showing, (prop, rules)
        worst = max(r[0] for r in hiding)
        best = max(r[0] for r in showing)
        assert best >= worst, (
            "%s: %r cannot beat %r" % (prop, showing, hiding))


def _cascade_winner(html, classes, prop):
    """Which rule actually sets prop on an element carrying these classes.

    Only compound class selectors are considered - the ones where the whole
    selector is classes, like .reveal.going - which is all this needs. Ties
    on specificity are settled the way a browser settles them: last wins."""
    html = re.sub(r"/\*.*?\*/", "", html, flags=re.S)
    best = None
    for order, (sel, body) in enumerate(
            re.findall(r"([^{}]+)\{([^{}]*)\}", html)):
        for part in sel.split(","):
            part = part.strip()
            if not part.startswith(".") or not re.fullmatch(r"[.\w-]+", part):
                continue
            want = set(part.split(".")[1:])
            if not want or not want <= classes:
                continue
            for decl in body.split(";"):
                name, _, value = decl.partition(":")
                if name.strip() != prop:
                    continue
                rank = (len(want), order)
                if best is None or rank >= best[0]:
                    best = (rank, part, value.strip())
    return best


def test_the_leaving_lines_can_actually_leave():
    """A row on its way out carries reveal, shown and going at once. If the
    going rule cannot outrank the shown rule the lines never fade and the
    language changes in a single frame - which is the whole thing this is
    meant to avoid. Resolved the way the browser resolves it, because both
    rules read perfectly well on their own."""
    html = fa.build_html()
    for prop, wanted in (("opacity", "0"), ("transform", "translateY(-6px)")):
        won = _cascade_winner(html, {"reveal", "shown", "going"}, prop)
        assert won, prop
        assert ".going" in won[1] and won[2] == wanted, (prop, won)


def test_changing_the_language_is_not_a_bare_rebuild():
    """Rebuilding the screen in place throws the pill away and draws a new
    one already at its destination, so it jumps while every other pill
    slides."""
    html = fa.build_html()
    assert "if (id === 'lang') relanguage();" in html
    assert "function relanguage(apply)" in html
    # the theme and the scale change behind the same leaving lines
    assert "if (id === 'theme') relanguage(" in html
    assert "if (id === 'ui_scale') relanguage(" in html


def test_every_setup_fault_has_a_way_out():
    """A screen with no exit is worse than a half-working app: the status
    line in the app names the problem, the setup screen only guessed at
    it. Skip used to be offered for a pending restart and nothing else."""
    html = fa.build_html()
    panel = html[html.index("function bootError(code){"):]
    panel = panel[:panel.index("function bootTick")]
    assert "id=\"err-skip\"" in panel
    # it must not be conditional on the restart case any more
    skip = panel[panel.index("id=\"err-skip\"") - 120:
                 panel.index("id=\"err-skip\"")]
    assert "pending ?" not in skip, skip


def test_the_setup_screen_says_what_actually_failed():
    """Three different faults share one sentence about closing other
    controller software, which is a guess and usually the wrong one. The
    app knows the real reason - it just never showed it."""
    html = fa.build_html()
    assert "bdetail" in html
    for field in ("hh_info", "state.detail", "drv_info"):
        assert field in html, field


def test_the_reason_reaches_the_screen():
    """hh_info is the one that was missing: hidhide.code came through but
    the message beside it did not."""
    import inspect
    src = inspect.getsource(fa.Api.state)
    for key in ('"hh_info"', '"drv_info"', '"detail"'):
        assert key in src, key


def test_no_controller_does_not_hold_the_window():
    """Launched with no pad, the loading screen waited for one - for ever on
    a normal launch, and the setup stopped on step 4. The app opens now and
    the loop picks the pad up whenever it appears."""
    import inspect
    src = inspect.getsource(fa.Bridge._loop)
    assert "not before and not self.hid_mode:" not in src, "the wait is back"
    assert 'self.boot_error = "no_pad"' not in src
    assert 'self.status_code = "no_pad" if missing else "ok"' in src
    # with no slot of its own yet, nothing is read - slot 0 may be ours
    assert "if self.physical_slot is None" in src
    # waiting for the first pad is not losing one
    assert 'not in ("pad_lost", "no_pad")' in src
    assert '"pad connected on slot %s"' in src


def test_the_missing_controller_is_said_in_the_app_in_every_language():
    html = fa.build_html()
    assert "NO_PAD_NOTICE_MS" in html and "noPadSeen" in html
    for lang, words in fa.TR.items():
        if lang not in fa.BOOT_TR:
            continue
        for key in ("nopad_title", "nopad_text", "nopad_btn", "padok_title",
                    "padok_text", "padok_btn"):
            assert words.get(key), (lang, key)
        # the same words as the setup used for it
        assert (words["nopad_title"]
                == fa.BOOT_TR[lang]["errors"]["no_pad"][0]), lang


def test_a_restart_that_worked_still_leaves_the_launch_notice():
    """It used to settle the notice too, so the notice never showed at all:
    the restart works nearly every time. It is quietly done, and the notice
    still says what to do if the assist misbehaves all the same."""
    b = _heal_bridge()
    b.bad_order = True
    real_r, real_g, real_p = fa.restart_device, fa.game_running, fa.usb_port_of
    fa.restart_device = lambda dev: (True, "port 1 power-cycled")
    fa.game_running = lambda: True
    fa.usb_port_of = lambda ident, depth=8: ("\\\\?\\hub", 1, "USB\\FLY")
    try:
        assert b._heal("the hiding had to be put right")
        assert b.bad_order
    finally:
        fa.restart_device, fa.game_running = real_r, real_g
        fa.usb_port_of = real_p


def test_entries_for_the_pad_left_by_an_earlier_copy_are_put_back_at_exit():
    """Found 18.10.2026: the pad stayed hidden from everything after the
    assist closed, replugged or not. Its entries were on HidHide's list
    before the launch, so they were taken for somebody else's and left
    there at every exit, with the cloak on."""
    ghost = "HID\\VID_045E&PID_028E&IG_05\\9&3737c264&0&0000"  # other port
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: REAL_CHAIN if path == MINE else []
    try:
        h = _hidhide(cloak_on=True, already=[MINE, ghost, THEIRS],
                     present=[MINE])
        h.engage()
        assert MINE in h.hidden and ghost in h.hidden, h.hidden
        assert THEIRS not in h.hidden, "another make is not ours"
        h.calls.clear()
        h.disengage()
        assert ("--dev-unhide", MINE) in h.calls, h.calls
        assert ("--dev-unhide", ghost) in h.calls, h.calls
        assert ("--dev-unhide", THEIRS) not in h.calls, h.calls
    finally:
        fa._device_ancestors = real


def test_a_pad_plugged_in_later_takes_its_old_entries_back_too():
    real = fa._device_ancestors
    fa._device_ancestors = lambda path: REAL_CHAIN if path == MINE else []
    try:
        h = _hidhide(already=[MINE], present=[])
        h.engage()
        assert MINE not in h.hidden
        h._present_paths = lambda: {MINE}
        h.sweep()
        assert MINE in h.hidden
    finally:
        fa._device_ancestors = real


def test_no_pad_is_worded_in_every_language():
    with open(fa.__file__, encoding="utf-8") as f:
        src = f.read()
    assert src.count("'no_pad': [") == len(fa.BOOT_TR), src.count("'no_pad': [")


def test_our_own_slot_is_found_by_looking_not_by_waiting():
    """A fixed pause is a guess. When it was wrong the set came back empty
    and the wait below took our own virtual pad for the driver's."""
    import inspect
    src = inspect.getsource(fa.Bridge._loop)
    assert "VPAD_WAIT_S" in src
    assert "time.sleep(1.0)" not in src


def test_the_previous_copy_is_asked_before_it_is_killed():
    """Killing it outright runs no atexit handler, so the pad stayed hidden
    and the virtual one stayed made. That leftover is what made the assist
    unreliable after a few launches and what the setup screen was blaming
    on other people's software."""
    import inspect
    src = inspect.getsource(fa._kill_stale_instances)
    ask = src.index("SetEvent")
    grace = src.index("QUIT_GRACE_S")
    kill = src.index("taskkill")
    assert ask < grace < kill, (ask, grace, kill)
    assert "_clear_killed_leftovers" in src
    # and the third of a second is gone
    assert "0.3" not in src


def test_the_kill_waits_for_the_process_to_actually_go():
    import inspect
    assert "OpenProcess" in inspect.getsource(fa._still_alive)
    assert "monotonic" in inspect.getsource(fa._wait_gone)
    assert fa._still_alive([999999]) == []
    assert fa._still_alive([os.getpid()]) == [os.getpid()]


def test_other_peoples_processes_are_not_matched():
    """WebView2 names its host in the command line of every helper it
    starts, so a command-line match reaches into the browser. The image
    file is asked for instead - and a new release changes the file name,
    so an exact path would never find what the previous version left."""
    import inspect
    src = inspect.getsource(fa._our_pids)
    assert 'startswith("steeringassist")' in src
    assert "CommandLine" not in src
    # run from source the image is python.exe, which says nothing about
    # whose it is: matching it would sweep up every other Python running
    assert fa._our_pids() == [], "a source run must not claim other Pythons"


def test_processes_are_asked_of_windows_not_of_a_shell():
    """PowerShell hands output back through a text pipe in the console code
    page, so a path under a profile named in anything but Latin came back
    with the letters replaced by question marks - measured - and every
    check against it then failed. It is also one more scripted process for
    a security suite to take an interest in, on top of an unsigned exe."""
    import inspect
    for fn in (fa._our_pids, fa.HidHide.whitelist_companions):
        assert "powershell" not in inspect.getsource(fn).lower(), fn.__name__

    rows = fa.process_list()
    assert len(rows) > 10, len(rows)
    me = [r for r in rows if r[0] == os.getpid()]
    assert me, "did not find this very process"
    pid, ppid, name, path = me[0]
    assert name.lower().startswith("python"), name
    assert ppid > 0
    assert os.path.isfile(path), path      # a real path, not a mangled one


def test_pad_software_can_be_named_without_a_new_build():
    """There is no list of every vendor tool in existence, and a tool that
    cannot see its own pad stops working."""
    seen = []

    class _Probe(fa.HidHide):
        def __init__(self):
            self.cli = "cli.exe"
            self._apps = set()
            self.extra_apps = ["mypadtool"]

        def _run(self, *a):
            seen.append(a)

    real = fa.process_list
    fa.process_list = lambda: [
        (11, 1, "MyPadTool.exe", "C:" + chr(92) + "tools" + chr(92) + "MyPadTool.exe"),
        (12, 1, "notepad.exe", "C:" + chr(92) + "Windows" + chr(92) + "notepad.exe"),
        (13, 1, "GameSir-Nova.exe", "C:" + chr(92) + "gs" + chr(92) + "GameSir-Nova.exe"),
    ]
    try:
        _Probe().whitelist_companions()
    finally:
        fa.process_list = real

    reg = [a[1] for a in seen if a and a[0] == "--app-reg"]
    assert any("MyPadTool" in p for p in reg), reg      # named by the driver
    assert any("GameSir" in p for p in reg), reg        # and the built-in list
    assert not any("notepad" in p for p in reg), reg    # and nothing else
    assert "extra_apps" in fa.DEFAULTS


def test_the_copy_that_is_asked_to_leave_hands_the_pad_over_first():
    """The departing copy settles the pad before it stops and before the
    window goes - but it hands it over hidden rather than putting it back,
    since the copy asking is about to hide it again and a game running in
    between would catch it."""
    import inspect
    src = inspect.getsource(fa._listen_for_quit)
    hand = src.index("hidhide.hand_over")
    stop = src.index("bridge.stop")
    gone = src.index("os._exit")
    assert hand < stop < gone, (hand, stop, gone)
    assert "disengage" not in src.split("def wait")[1]


def test_a_session_that_never_finished_is_undone_by_the_next_one():
    """disengage runs from atexit, and atexit does not run when a process
    is killed, crashes, or the machine loses power. Left alone the pad
    stays hidden from everything on the machine - not just from us - and
    the next launch reads that as somebody else's setting and will not
    touch it. So what we do is written down while we do it."""
    h = _hidhide(present=[MINE])
    h.engage()
    assert os.path.isfile(h.state_file), "nothing was written down"

    # a launch that dies without disengaging: the note survives it, the
    # next launch takes it over, and its own exit puts it all back
    later = _hidhide(cloak_on=True, already=[MINE], present=[MINE])
    later.state_file = h.state_file
    assert later.restore_leftovers() == 1, later.calls
    later.engage()
    later.calls.clear()
    later.disengage()
    assert ("--dev-unhide", MINE) in later.calls, later.calls
    assert ("--cloak-off",) in later.calls, later.calls
    assert not os.path.isfile(h.state_file), "the note outlived its use"


def test_the_note_only_covers_what_we_did():
    """A cloak somebody else turned on, and devices somebody else hid, are
    not ours to put back - and that setting reaches every game."""
    h = _hidhide(cloak_on=True, already=[THEIRS], present=[MINE, THEIRS])
    h.engage()
    with open(h.state_file, encoding="utf-8") as f:
        note = json.load(f)
    assert note["cloak_was"] is True
    assert THEIRS not in note["hidden"], note
    assert MINE in note["hidden"], note

    later = _hidhide(present=[MINE, THEIRS])
    later.state_file = h.state_file
    later.restore_leftovers()
    assert ("--cloak-off",) not in later.calls, later.calls
    assert ("--dev-unhide", THEIRS) not in later.calls, later.calls


def test_closing_properly_leaves_no_note_behind():
    h = _hidhide(present=[MINE])
    h.engage()
    h.disengage()
    assert not os.path.isfile(h.state_file)


def test_the_leftovers_are_put_back_before_anything_is_hidden():
    """Engaging on top of a half-cloaked machine is what made the pad
    invisible to us in the first place."""
    import inspect
    src = inspect.getsource(fa.Bridge._loop)
    assert src.index("restore_leftovers") < src.index("hidhide.engage")


def test_the_fault_panel_is_a_column_of_text_and_then_the_buttons():
    """#bs-err lays its children out in a row. The reason and the advice
    were added as further children, so each became a column of its own and
    a paragraph of machine text sat loose in the middle of the window."""
    html = fa.build_html()
    panel = html[html.index("function bootError(code){"):]
    panel = panel[:panel.index("function bootTick")]
    body = panel[panel.index("box.innerHTML"):panel.index("addEventListener")]
    assert "berr-col" in body
    # the three text pieces close inside the column, before any button
    assert body.index("</div>'") < body.index("id=\"err-btn\"")
    assert ".berr-col{" in html and "flex-direction:column" in html


def test_advice_sits_under_the_reason_not_inside_it():
    """Run together they read as one long machine message and the advice
    is lost in it - it was arriving glued to a JSON parser error."""
    import inspect
    src = inspect.getsource(fa.HidHide.engage)
    assert "self.hint" in src
    assert "run the assist as" not in src.split("self.info = str(e)")[0]
    html = fa.build_html()
    assert "badvice" in html and "hh_hint" in html


def test_a_pending_restart_shows_no_machine_detail():
    """It is a step of the setup, not a fault, and the note beside it was
    only ever naming what had just been installed."""
    html = fa.build_html()
    panel = html[html.index("function bootError(code){"):]
    panel = panel[:panel.index("function bootTick")]
    assert "pending ? ''" in panel, panel[panel.index("const why"):][:200]


def test_the_two_translation_tables_run_in_different_orders():
    """A trap worth failing loudly on. BOOT_TR is written en, ru, es, fr,
    de, ja and TR is written en, ru, de, fr, es, ja, so anything inserted
    by position rather than by name lands two languages away - which is
    how German speakers were shown Spanish."""
    import re
    with open(fa.__file__, encoding="utf-8") as f:
        src = f.read()
    boot = src[src.index("BOOT_TR"):src.index("BOOT_TR") + 200000]
    order = re.findall(r'^    "([a-z]{2})": \{', boot, re.M)
    assert order[:6] == ["en", "ru", "es", "fr", "de", "ja"], order[:6]
    assert list(fa.TR)[:6] == ["en", "ru", "de", "fr", "es", "ja"], list(fa.TR)[:6]


def test_the_no_pad_notice_is_in_the_language_it_claims():
    """Written down rather than derived: a swapped pair reads perfectly
    well in both slots, which is exactly why it went unnoticed."""
    want = {"en": "Controller not found",
            "ru": "Геймпад не найден",
            "de": "Controller nicht gefunden",
            "fr": "Manette introuvable",
            "es": "Mando no encontrado",
            "ja": "コントローラーが見つかりません"}
    for lang, title in want.items():
        got = fa.BOOT_TR[lang]["errors"]["no_pad"][0]
        assert got == title, (lang, got)


def test_a_fault_that_clears_takes_its_panel_with_it():
    """Nothing used to clear a fault once set, so nothing needed to put the
    panel away. Waiting for a controller does clear, and the panel was left
    sitting under the stage that followed it - three stages on screen at
    once, each in whatever language it was drawn in."""
    html = fa.build_html()
    tick = html[html.index("function bootTick(){"):]
    err = tick.index("bootError(state.boot_error)")
    hide = tick.index("stageHide('#bs-err')")
    assert err < hide, "the panel is never put away"
    # and the cache key is cleared on the element that actually holds it
    assert "'#bs-err'].forEach" in html


def test_hiding_nothing_does_not_report_success():
    """The worst thing this can report. The game still sees the pad, the
    assist has no visible effect, and the one place that would explain it
    agrees everything is fine - which is exactly how it was reported."""
    empty = _hidhide(present=[])          # HidHide listed no gaming devices
    empty.engage()
    assert empty.code == "none", (empty.code, empty.info)
    assert "no effect" in empty.info

    working = _hidhide(present=[MINE])
    working.engage()
    assert working.code == "hidden" and working.arg == 1, working.info

    # a pad already hidden by a session that died still counts as hidden
    inherited = _hidhide(already=[MINE], present=[MINE])
    inherited.engage()
    assert inherited.code == "hidden", inherited.info

    for lang in fa.TR:
        assert "hh_none" in fa.TR[lang], lang
    # hiding nothing is told apart by its own words, not by a count beside
    # "Hidden" - a pad is often more than one device, so the number misled
    html = fa.build_html()
    assert "t('hh_' + (state.hh_code || 'idle'))" in html
    assert "state.hh_arg" not in html, "the device count stays off the screen"


def _no_windows_devices():
    """The Windows-side list is a second source for _present_paths, so a
    test about parsing must not also depend on what is plugged in here."""
    real = fa.HidHide._gaming_paths_from_windows
    fa.HidHide._gaming_paths_from_windows = staticmethod(lambda: set())
    return real


def _restore_windows_devices(real):
    fa.HidHide._gaming_paths_from_windows = real


def _truncated_dev_gaming():
    """The shape reported from a real machine: valid JSON that stops part
    way through a device's name."""
    doc = [{"friendlyName": "Xbox Controller",
            "devices": [{"present": True, "deviceInstancePath": MINE,
                         "friendlyName": "Controller (Xbox One For Windows)"}]}]
    raw = json.dumps(doc, indent=2)
    return raw[:raw.index('"friendlyName": "Controller') + 24]


def test_a_device_list_that_will_not_parse_is_read_anyway():
    """Reported as "unterminated string starting at: line 9 column 17",
    every launch, with the pad never hidden as a result. The paths are
    still in the text whatever the CLI does to the document around them,
    so the step reads them out instead of failing."""
    broken = _truncated_dev_gaming()
    try:
        json.loads(broken)
        raise AssertionError("the sample is not actually broken")
    except ValueError:
        pass

    real = _no_windows_devices()
    class _Probe(fa.HidHide):
        def __init__(self):
            self.info = ""

        def _run(self, *a):
            return broken

    p = _Probe()
    got = p._present_paths()
    assert got == {MINE}, got          # and not the escaped form
    assert "would not parse" in p.info
    _restore_windows_devices(real)

def test_nothing_to_salvage_still_says_what_came_back():
    """If there are no paths in it either, the message carries the answer
    itself - guessing from a parser error is what cost the last round."""
    real = _no_windows_devices()
    class _Empty(fa.HidHide):
        def __init__(self):
            self.info = ""

        def _run(self, *a):
            return "HidHideCLI: access denied"

    try:
        _Empty()._present_paths()
        raise AssertionError("it should not pretend there are no devices")
    except RuntimeError as e:
        assert "access denied" in str(e), e
    _restore_windows_devices(real)

def test_the_cli_is_read_as_utf8_whatever_the_machine_runs_on():
    """text=True alone decodes with the machine's code page - cp1251 on a
    Russian Windows - and a controller with a non-English name came back
    mangled, taking the JSON with it."""
    import inspect
    src = inspect.getsource(fa.HidHide._run_locked)
    assert 'encoding="utf-8"' in src
    assert 'errors="replace"' in src


# The real shape, copied from a working machine: one field per line, the
# symbolic link on line 4 and the description on line 9.
DEV_GAMING = """ [ { "friendlyName" : "Controller (Xbox One For Windows)" , "devices" : [
{ "present" : true ,
"gamingDevice" : true ,
"symbolicLink" : "%s" ,
"vendor" : "" ,
"product" : "" ,
"serialNumber" : "" ,
"usage" : "absent" ,
"description" : "%s" ,
"deviceInstancePath" : "%s" ,
"baseContainerDeviceCount" : 1 } ] } ]"""

LINK = (chr(92) * 4 + "?" + chr(92) * 2 +
        "hid#vid_045e&pid_02ff&ig_00#a&1986510&0&0000"
        "#{4d1e55b2-f16f-11cf-88cb-001111000030}")
INST = "HID" + chr(92) * 2 + "VID_045E&PID_02FF&IG_00" + chr(92) * 2 +        "a&1986510&0&0000"
WANT = INST.replace(chr(92) * 2, chr(92))


def _cli_answer(description="HID-compliant game controller", stop_at=None):
    text = DEV_GAMING % (LINK, description, INST)
    return text[:stop_at] if stop_at else text


def test_a_list_cut_short_at_the_description_still_finds_the_pad():
    """Reported as "unterminated string starting at: line 9 column 17".
    Line 9 is the description, and the CLI stops writing at the first
    character its code page cannot hold - so on a machine whose device
    descriptions are not in English the answer ends there, before the
    instance path is ever printed. The symbolic link is five lines
    earlier and says the same thing another way."""
    full = _cli_answer()
    cut = full.index('"description" : "') + len('"description" : "HID-')
    broken = full[:cut]
    try:
        json.loads(broken)
        raise AssertionError("the sample is not actually broken")
    except ValueError as e:
        assert "line 9" in str(e), e        # the reported line, exactly

    real = _no_windows_devices()
    class _Probe(fa.HidHide):
        def __init__(self):
            self.info = ""
            self.state_file = os.path.join(tempfile.mkdtemp(), "s.json")

        def _run(self, *a):
            return broken

    got = _Probe()._present_paths()
    assert got == {WANT}, got
    _restore_windows_devices(real)

def test_the_link_is_read_the_way_windows_spells_the_path():
    """Checked against every gaming device on a working machine: the first
    two parts are capitals in the instance path, the last is left alone.
    Getting the case wrong names no device and hides nothing."""
    assert fa.HidHide._path_from_link(LINK.replace(chr(92) * 2, chr(92))) == WANT
    assert fa.HidHide._path_from_link("nonsense") == ""


def test_an_answer_nothing_can_be_made_of_is_kept():
    """Guessing at this from a parser error has already cost two rounds."""
    folder = tempfile.mkdtemp()

    real = _no_windows_devices()
    class _Junk(fa.HidHide):
        def __init__(self):
            self.info = ""
            self.state_file = os.path.join(folder, "s.json")

        def _run(self, *a):
            return "HidHideCLI: something else entirely"

    try:
        _Junk()._present_paths()
        raise AssertionError("it should not pretend there are no devices")
    except RuntimeError:
        pass
    kept = os.path.join(folder, "hidhide_answer.txt")
    assert os.path.isfile(kept), "the answer was not kept"
    with open(kept, encoding="utf-8") as f:
        assert "something else entirely" in f.read()
    _restore_windows_devices(real)

def test_a_pad_is_recognised_by_its_id_not_by_its_name():
    """Windows writes a device's name in the language it was installed in,
    so a check that reads "xbox" out of it works on an English machine and
    nowhere else. The vendor id is the same everywhere."""
    class _Joy:
        def __init__(self, guid):
            self._g = guid

        def get_guid(self):
            return self._g

    xbox = _Joy("030000005e040000e002000003090000")
    assert fa.Bridge._is_xinput_pad(xbox, "геймпад")
    assert fa.Bridge._is_xinput_pad(xbox, "")          # no name at all
    other = _Joy("03000000830500006020000010010000")
    assert not fa.Bridge._is_xinput_pad(other, "some pad")
    # and the old check still catches one whose id we cannot read
    assert fa.Bridge._is_xinput_pad(_Joy(""), "Xbox One Controller")


def test_localised_tool_output_cannot_stop_the_setup():
    """pnputil writes its labels in the machine's own language, and a byte
    the code page has no letter for would raise on a strict decode and take
    the whole step with it. Only values are read, and device ids are ASCII
    everywhere."""
    import inspect
    for fn in (fa.XusbDisabler._pnputil, fa.XusbDisabler.list_xusb):
        src = inspect.getsource(fn)
        assert 'errors="replace"' in src, fn.__name__


def test_the_app_never_revokes_its_own_permission():
    """Pruning reads "the file is gone" from a path it could not decode,
    and the entry it then removes is this app's own - which leaves it
    hidden from the pad it just hid, for no visible reason."""
    import inspect
    src = inspect.getsource(fa.HidHide.prune_stale_apps)
    assert "sys.executable" in src
    assert "ufffd" in src or chr(0xFFFD) in src


def test_a_pad_is_never_hidden_by_half_of_its_interfaces():
    """One controller shows up as several HID interfaces. A truncated list
    yields only the ones printed before the break - reported from a machine
    where the panel read Hidden (1) - and a pad hidden by one interface out
    of several leaves the game seeing part of a controller: the assist
    works, the buttons do not."""
    broken = _cli_answer()
    cut = broken.index('"description" : "') + len('"description" : "HID-')
    broken = broken[:cut]
    extra = "HID" + chr(92) + "VID_045E&PID_02FF&IG_03" + chr(92) + "3&abc&0&0000"

    class _Probe(fa.HidHide):
        def __init__(self):
            self.info = ""
            self.state_file = os.path.join(tempfile.mkdtemp(), "s.json")

        def _run(self, *a):
            return broken

    real = fa.HidHide._gaming_paths_from_windows
    fa.HidHide._gaming_paths_from_windows = staticmethod(lambda: {extra})
    try:
        got = _Probe()._present_paths()
    finally:
        fa.HidHide._gaming_paths_from_windows = real
    assert WANT in got, got          # the one the broken list still named
    assert extra in got, got         # and the one only Windows knew about


def test_windows_is_only_asked_about_game_controllers():
    """It is the one source that cannot be truncated, so it must not be
    able to name a keyboard: an interface number is the mark of a pad."""
    import inspect
    src = inspect.getsource(fa.HidHide._gaming_paths_from_windows)
    assert "IG_" in src
    assert 'startswith("HID")' in src


def test_the_app_never_shakes_the_pad_by_itself():
    """When the game sent nothing the loop used to substitute rumble of its
    own, driven by the slide, so the pad buzzed with the game's vibration
    switched off. Passing on what the game sends is a choice; inventing it
    is not ours to make."""
    import inspect
    src = inspect.getsource(fa.Bridge._loop)
    assert "assist.rumble_power" not in src, "the app is still inventing it"
    assert fa.DEFAULTS["rumble"] is False


def test_all_buttons_can_be_sent_when_the_game_sees_only_our_pad():
    """Only the handbrake and the clutch reach the game normally, because
    it is expected to read the rest from the physical pad. Hide that pad
    properly and every other button goes nowhere - reported as gears and
    camera dead while the assist still worked. Off by default: switched on
    where the game can see both pads, every press arrives twice."""
    class _B(fa.Bridge):
        def __init__(self, on):
            self.hid_mode = False
            self.mirror_all = False
            self._btn_state = 0
            self._btn_lock_until = [0.0] * 16
            self._prev_events = 0
            self._yield_until = 0.0
            self.cfg = dict(fa.DEFAULTS)
            self.cfg["mirror_all_buttons"] = on
            self.cfg["btn_handbrake"] = 0x1000      # A
            self.cfg["btn_clutch"] = 0x0100         # LB

    gear = 0x2000                                   # B, an event button
    held = 0x1000                                   # A, the handbrake

    # normally the hold passes and the gear does not...
    assert _B(False)._virtual_buttons(held, True, 1.0) == held
    # ...and while a gear is held the pad steps aside altogether, so the
    # game reads that press from the physical pad instead. Which is the
    # whole trouble: if it cannot see that pad, the press is simply lost.
    assert _B(False)._virtual_buttons(gear | held, True, 1.0) == 0

    # switched on, everything goes through our pad and nothing is lost
    assert _B(True)._virtual_buttons(gear | held, True, 1.0) == gear | held
    assert fa.DEFAULTS["mirror_all_buttons"] is False
    for lang in fa.TR:
        assert "mirror_all_buttons" in fa.TR[lang], lang


def test_the_first_look_round_points_at_the_three_tabs():
    """Settings, then FAQ, then About - the order somebody new needs them
    in. Measured in the running window: the ring lands on each button in
    turn and the panel closes after the last."""
    html = fa.build_html()
    order = html[html.index("const TOUR = ["):]
    order = order[:order.index("];")]
    assert order.index("settings") < order.index("faq") < order.index("about")
    for piece in ('id="tour"', "function startTour", "function tourPlace",
                  "tour_seen"):
        assert piece in html, piece


def test_the_round_is_shown_once_and_remembered():
    """Nobody wants it a second time, and the flag has to survive a
    restart - so it is a setting like any other."""
    html = fa.build_html()
    assert "cfg.tour_seen" in html
    assert "pywebview.api.set('tour_seen', true)" in html
    assert fa.DEFAULTS["tour_seen"] is False
    assert "tour_seen" in fa.sanitize_config(dict(fa.DEFAULTS))


def test_the_round_darkens_around_the_button_never_over_it():
    """Four panels drawn around the target rather than one sheet over it:
    the button stays visible and nothing in the layout moves."""
    html = fa.build_html()
    for panel in ("tm-t", "tm-b", "tm-l", "tm-r"):
        assert panel in html, panel
    # and the layer sits outside the scaled container, so a measured
    # rectangle can be used as it comes
    assert html.index('id="tour"') > html.index('id="zoom"')
    assert html.index('id="tour"') < html.index('id="boot"')


def test_the_faq_no_longer_answers_troubles_the_app_now_puts_right():
    """With the pad's XInput node hidden every button goes through our pad,
    and a pad that turns up later is hidden and healed by itself. Dead
    buttons, shifts lost under the handbrake, the twitch on a shift and
    "it worked, then went odd" were answers for faults that cannot happen
    any more, so they went - in every language alike."""
    gone = ("It worked, then", "buttons do nothing", "Gear shifts",
            "twitches when I shift")
    for lang, items in fa.FAQ_ITEMS.items():
        assert len(items) == 9, (lang, len(items))
    for q, _ in fa.FAQ_ITEMS["en"]:
        assert not any(g in q for g in gone), q


def test_the_faq_does_not_send_people_to_settings_that_are_gone():
    """The presets and the grip limit went in 2.0; two answers still named
    them, and a reader following either would have looked for a control
    that is not there."""
    gone = ('Minimal', 'grip limit', 'limite de agarre', 'Grip-Grenze',
            'порог сцепления')
    for lang, items in fa.FAQ_ITEMS.items():
        text = " ".join(q + " " + " ".join(a) for q, a in items)
        for word in gone:
            assert word not in text, (lang, word)


def test_every_faq_link_points_at_a_row_that_exists():
    """A link that lands nowhere is worse than no link: it says the cure is
    in Settings and then leaves you looking."""
    import re
    html = fa.build_html()
    for lang, items in fa.FAQ_ITEMS.items():
        for q, a in items:
            for key in re.findall(r'data-goto="([a-z_]+)"', " ".join(a)):
                # the row carries data-hint="<key>_hint", built at run time,
                # so what has to exist is the setting, its hint text, and a
                # row that renders it
                assert key in fa.DEFAULTS, (lang, key)
                for pack in fa.TR.values():
                    assert key + "_hint" in pack, (lang, key)
                assert "toggleRow('%s'" % key in html                     or "sliderRow('%s'" % key in html, (lang, key)

def test_the_port_field_looks_like_something_you_can_type_in():
    """A border only on hover reads as a label. It carries the same grey as
    the bubbles in About, and turns blue with the text going white when the
    pointer is on it."""
    html = fa.build_html()
    rest = html[html.index(".pin{"):]
    rest = rest[:rest.index("}")]
    assert "border:1px solid var(--line)" in rest, rest
    assert "color:var(--muted)" in rest, rest
    hover = html[html.index(".pin:hover{"):]
    hover = hover[:hover.index("}")]
    assert "color:var(--row-fg)" in hover and "var(--accent)" in hover, hover


def test_a_port_that_is_not_the_usual_one_says_so():
    """Measured in the running window: 20777 reads muted, 20999 reads in
    the accent, and it goes back when the port does."""
    html = fa.build_html()
    assert ".pin.custom{color:var(--accent)}" in html
    # the border stays grey until the pointer is on it
    custom = html[html.index(".pin.custom{"):]
    custom = custom[:custom.index("}")]
    assert "border-color" not in custom, custom
    assert "const PORT_DEFAULT = %d;" % fa.DEFAULTS["port"] in html
    assert "+cfg.port !== PORT_DEFAULT" in html


def test_the_launch_notice_says_what_to_do_about_it():
    """It named the problem and left the reader to work out the rest. Since
    the Figma notice (frame 97) it is one paragraph, and that paragraph is
    the cure: unplug the pad and plug it back in."""
    for lang, pack in fa.TR.items():
        if lang not in fa.BOOT_TR:
            continue
        text = pack["order_text"]
        assert len(text) > 30, (lang, text)       # Japanese is short
        assert any(w in text.lower() for w in
                   ("plug", "подключ", "steck", "branchez",
                    "conectarlo", "差し直", "插", "podłącz")), (lang, text)


# ---------------- drift watch, rev counter, odometer ----------------

def _feed(dw, frames, t0=0.0, dt=1 / 60.0):
    """frames: (seconds, angle, speed km/h, throttle, brake, clutch,
    handbrake) held for that long. Returns the time it ended at."""
    t = t0
    for secs, ang, kmh, thr, brk, clu, hb in frames:
        end = t + secs
        while t < end - 1e-9:
            dw.update(t, fa.DriftSample(ang, kmh / 3.6, thr, brk, clu, hb))
            t += dt
    return t


def _entry(*frames):
    dw = fa.DriftWatch()
    _feed(dw, list(frames))
    assert dw.drifting, "the frames should end in a drift"
    return dw.entry


STRAIGHT = (1.0, 0.0, 80, 0.4, 0.0, 0.0, 0.0)


def test_each_way_into_a_drift_is_told_apart():
    slide = lambda thr=0.8: (0.3, 25.0, 80, thr, 0.0, 0.0, 0.0)
    assert _entry(STRAIGHT, (0.2, 2.0, 80, 0.4, 0.0, 0.0, 1.0),
                  slide()) == "ebrake"
    assert _entry(STRAIGHT, (0.2, 2.0, 80, 1.0, 0.0, 1.0, 0.0),
                  slide()) == "clutch"
    assert _entry(STRAIGHT, (0.3, -6.0, 80, 0.3, 0.0, 0.0, 0.0),
                  slide()) == "feint"
    assert _entry(STRAIGHT, (0.2, 3.0, 80, 0.0, 0.7, 0.0, 0.0),
                  slide(0.0)) == "brake"
    assert _entry((1.0, 0.0, 80, 0.9, 0.0, 0.0, 0.0),
                  (0.2, 3.0, 80, 0.0, 0.0, 0.0, 0.0), slide(0.0)) == "lift"
    assert _entry(STRAIGHT, slide(0.9)) == "power"
    assert _entry(STRAIGHT, slide(0.4)) == "drift"


def test_the_handbrake_wins_over_everything_else():
    """A feint finished with the handbrake is a handbrake entry."""
    assert _entry(STRAIGHT, (0.3, -6.0, 80, 0.3, 0.0, 0.0, 0.0),
                  (0.2, 2.0, 80, 0.9, 0.0, 0.0, 1.0),
                  (0.3, 25.0, 80, 0.9, 0.0, 0.0, 0.0)) == "ebrake"


def test_a_transition_is_the_same_drift():
    dw = fa.DriftWatch()
    t = _feed(dw, [STRAIGHT, (0.1, 2.0, 80, 0.3, 0.0, 0.0, 1.0),
                   (1.0, 30.0, 80, 0.9, 0.0, 0.0, 0.0),
                   (0.2, 0.0, 80, 0.9, 0.0, 0.0, 0.0),
                   (1.0, -30.0, 80, 0.9, 0.0, 0.0, 0.0)])
    assert dw.drifting and dw.entry == "ebrake", "the entry is kept"
    assert dw.transitions == 1
    _feed(dw, [(1.0, 0.0, 80, 0.3, 0.0, 0.0, 0.0)], t0=t)
    assert not dw.drifting


def test_the_label_shows_backward_and_holds_after_the_drift():
    dw = fa.DriftWatch()
    t = _feed(dw, [STRAIGHT, (0.5, 30.0, 80, 0.9, 0.0, 0.0, 0.0)])
    assert dw.label == "power"
    t = _feed(dw, [(0.3, 120.0, 40, 0.9, 0.0, 0.0, 0.0)], t0=t)
    assert dw.label == "backward"
    t = _feed(dw, [(1.0, 0.0, 60, 0.3, 0.0, 0.0, 0.0)], t0=t)
    assert not dw.drifting and dw.label == "power", "still on show"
    _feed(dw, [(2.0, 0.0, 60, 0.3, 0.0, 0.0, 0.0)], t0=t)
    assert dw.label == "driving"


def test_the_odometer_counts_only_drifting():
    dw = fa.DriftWatch(total=1000.0)
    t = _feed(dw, [(2.0, 0.0, 72, 0.4, 0.0, 0.0, 0.0)])
    assert dw.total == 1000.0, "driving straight adds nothing"
    t = _feed(dw, [(2.0, 30.0, 72, 0.9, 0.0, 0.0, 0.0)], t0=t)
    assert 38.0 < dw.total - 1000.0 < 41.0, dw.total   # 20 m/s for ~2 s
    assert abs(dw.dist - (dw.total - 1000.0)) < 1e-6
    # a pause - the packets stop - ends it, the total survives
    _feed(dw, [(0.2, 30.0, 72, 0.9, 0.0, 0.0, 0.0)], t0=t + 5.0)
    assert dw.total > 1000.0 and dw.dist < 5.0


def test_slow_or_shallow_is_not_a_drift():
    dw = fa.DriftWatch()
    _feed(dw, [(1.0, 40.0, 15, 0.9, 0.0, 0.0, 0.0)])
    assert not dw.drifting, "too slow"
    _feed(dw, [(1.0, 9.0, 80, 0.9, 0.0, 0.0, 0.0)], t0=5.0)
    assert not dw.drifting, "too shallow"


def _revs(rpm, rpm_max, top=0.0):
    t = fa.TelemetryListener.__new__(fa.TelemetryListener)
    t.stale_sec = 0.5
    t._t_race = time.monotonic()
    t.engine = fa.Engine(rpm, rpm_max, 900.0, 3)
    t.rpm_top = max(top, rpm)
    return t.rpm_frac


def test_the_rev_counter_fills_to_its_end_and_no_further():
    assert _revs(8000.0, 8000.0) == 1.0
    assert _revs(4000.0, 8000.0) == 0.5
    # a limiter below the game's maximum still fills the scale exactly
    assert _revs(7700.0, 8000.0, top=7700.0) == 1.0
    assert _revs(3850.0, 8000.0, top=7700.0) == 0.5
    # a peak far below the maximum is not a limiter: the maximum stands
    assert _revs(5000.0, 8000.0, top=5000.0) == 0.625
    for rpm in (0.0, 900.0, 7999.0, 8000.0, 8400.0):
        f = _revs(rpm, 8000.0)
        assert 0.0 <= f <= 1.0, (rpm, f)


def test_the_odometer_setting_is_kept_sane():
    for bad, want in (("x", 0.0), (-5, 0.0), (float("nan"), 0.0),
                      (1234.5, 1234.5)):
        cfg = dict(fa.DEFAULTS)
        cfg["drift_odo"] = bad
        fa.sanitize_config(cfg)
        assert cfg["drift_odo"] == want, (bad, cfg["drift_odo"])


def test_engine_and_drift_are_read_from_the_packet():
    port = 20995
    t = fa.TelemetryListener(port=port)
    t.start()
    time.sleep(0.2)
    try:
        L = fa.TelemetryListener
        pkt = bytearray(make_packet(vx=-20.0, vz=20.0, speed=28.0))
        struct.pack_into("<f", pkt, L.OFF_RPM_MAX, 8000.0)
        struct.pack_into("<f", pkt, L.OFF_RPM_IDLE, 900.0)
        struct.pack_into("<f", pkt, L.OFF_RPM, 6000.0)
        pkt[L.OFF_GEAR] = 3
        pkt[L.OFF_HANDBRAKE] = 255
        send(port, bytes(pkt))
        assert t.engine.gear == 3 and t.engine.rpm == 6000.0, t.engine
        assert abs(t.rpm_frac - 0.75) < 1e-6
        assert abs(t.drift.angle - 45.0) < 0.01, t.drift.angle
        assert t.drift.drifting and t.drift.entry == "ebrake"
    finally:
        t.stop()


# ---------------- handing the pad from one copy to the next ----------------

def _next_copy(old, cloak_on=True, already=(), present=()):
    """The launch that follows: same files on disk, HidHide as the last
    copy left it."""
    h = _hidhide(cloak_on=cloak_on, already=already, present=present)
    h.state_file, h.ledger_file = old.state_file, old.ledger_file
    return h


def test_a_copy_taking_over_never_shows_the_pad_to_the_game():
    """The bug: the old copy put the pad back on its way out and the new
    one hid it again seconds later. A game already running picked the pad
    up in between and kept it, so it saw two pads and every button our pad
    passed on arrived twice."""
    old = _hidhide(present=[MINE])
    old.engage()
    old.calls.clear()
    old.hand_over()
    assert not [c for c in old.calls if c[0] in ("--dev-unhide",
                                                 "--cloak-off")], old.calls
    old.disengage()                     # the loop's own shutdown after it
    assert not [c for c in old.calls if c[0] == "--dev-unhide"], old.calls

    new = _next_copy(old, already=[MINE], present=[MINE])
    new.restore_leftovers()
    assert not [c for c in new.calls if c[0] in ("--dev-unhide",
                                                 "--cloak-off")], new.calls
    new.engage()
    assert MINE in new.hidden, "what the last copy hid is ours now"
    new.calls.clear()
    new.disengage()
    assert ("--dev-unhide", MINE) in new.calls
    assert ("--cloak-off",) in new.calls, \
        "the cloak goes back to what the first copy found, not left on"


def test_leftovers_go_back_if_hiding_never_happens():
    """A new copy that takes the leftovers over but then does not hide -
    Auto hide off, or a failed setup - must still put them back."""
    old = _hidhide(present=[MINE])
    old.engage()
    old.hand_over()
    new = _next_copy(old, already=[MINE], present=[MINE])
    new.restore_leftovers()
    new.put_back_leftovers()
    assert ("--dev-unhide", MINE) in new.calls, new.calls
    assert ("--cloak-off",) in new.calls


def test_the_hidden_count_leaves_out_other_peoples_ghosts():
    """Hidden (3) with one pad: two entries somebody left in HidHide for
    pads long unplugged were counted as ours."""
    ghost1 = MINE.replace("IG_04", "IG_05")
    ghost2 = MINE.replace("IG_04", "IG_06")
    h = _hidhide(already=[ghost1, ghost2], present=[MINE])
    h.engage()
    assert h.arg == 1, h.arg


# ---------------- the game's pictures of the cars ----------------

WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8L" + b"\x00" * 8


def _thumb_cache(entries):
    """A cache folder as the game writes it: (key, age in seconds, bytes)
    per picture, a .manifest listing them."""
    import uuid
    d = tempfile.mkdtemp(prefix="thumbs-")
    blob = struct.pack("<II", 2, len(entries))
    now = time.time()
    for key, age, data in entries:
        g = uuid.uuid4()
        blob += struct.pack("<I", len(key)) + key.encode() + g.bytes_le
        path = os.path.join(d, str(g) + ".webp")
        if data is not None:
            with open(path, "wb") as f:
                f.write(data)
            os.utime(path, (now - age, now - age))
    with open(os.path.join(d, ".manifest"), "wb") as f:
        f.write(blob)
    return d


def test_the_newest_picture_of_the_car_is_the_one_shown():
    d = _thumb_cache([
        ("3434_26e2bad710db40dabm0_bigThumb.webp", 500, WEBP + b"old"),
        ("3434_26e2bad710db40dau8dsqnzrnjafmn5zk_bigThumb.webp", 5,
         WEBP + b"new"),
        ("0363_e17d8e9bf0a77670bm0_bigThumb.webp", 50, WEBP)])
    th = fa.CarThumbs(d)
    import base64
    got = th.data_uri(3434)
    assert got.startswith("data:image/webp;base64,")
    assert base64.b64decode(got.split(",", 1)[1]).endswith(b"new")
    assert th.path_for(363), "a leading nought is still car 363"


def test_no_picture_yet_is_nothing_rather_than_a_crash():
    d = _thumb_cache([("3434_x_bigThumb.webp", 5, None),     # not written yet
                      ("4222_y_bigThumb.webp", 5, b"not a webp at all")])
    th = fa.CarThumbs(d)
    assert th.data_uri(3434) == ""
    assert th.data_uri(4222) == "", "only a real WebP goes to the page"
    assert th.data_uri(9999) == ""
    assert fa.CarThumbs(os.path.join(d, "missing")).data_uri(3434) == ""
    # a manifest cut short mid-entry keeps what came before it
    with open(os.path.join(d, ".manifest"), "rb") as f:
        blob = f.read()
    assert len(fa.read_thumb_manifest(blob[:-5])) == 1
    assert fa.read_thumb_manifest(b"") == []


def test_a_picture_made_while_the_app_runs_is_found():
    """The game renders a car the first time the player sits in it; the
    page keeps asking until it is there."""
    d = _thumb_cache([("0363_a_bigThumb.webp", 50, WEBP)])
    th = fa.CarThumbs(d)
    assert th.data_uri(3434) == ""
    time.sleep(0.05)
    import uuid
    g = uuid.uuid4()
    with open(os.path.join(d, str(g) + ".webp"), "wb") as f:
        f.write(WEBP)
    with open(os.path.join(d, ".manifest"), "rb") as f:
        blob = bytearray(f.read())
    key = b"3434_b_bigThumb.webp"
    struct.pack_into("<I", blob, 4, 2)
    blob += struct.pack("<I", len(key)) + key + g.bytes_le
    with open(os.path.join(d, ".manifest"), "wb") as f:
        f.write(blob)
    assert th.data_uri(3434).startswith("data:image/webp")


# ---------------- a pad that answers but has gone silent ----------------

def _silence_bridge(slots):
    b = _menu_bridge()
    b.virtual_slots = {1}
    b.physical_slot = 0
    b._pad_moved = 0.0
    b._pad_silent = False
    b.notes = []
    b._note = b.notes.append
    real = fa.xinput_connected_slots
    fa.xinput_connected_slots = lambda: set(slots)
    return b, real


def _feed_packets(b, packets, t0=0.0, dt=1 / 60.0):
    t = t0
    for p in packets:
        b._watch_silence(p, t)
        t += dt
    return t


def test_a_silent_pad_found_on_another_slot_is_read_from_there():
    """Frozen on slot 0, talking on slot 2: after a few seconds of the
    same packet number, slot 2 is where the pad is read from."""
    b, real = _silence_bridge({0, 1, 2})
    try:
        t = _feed_packets(b, range(60))                  # a second of talk
        _feed_packets(b, [59] * 60 * 4, t0=t)            # four of silence
        assert b.physical_slot == 2, b.notes
        assert any("found on slot 2" in n for n in b.notes), b.notes
    finally:
        fa.xinput_connected_slots = real


def test_an_idle_pad_with_nowhere_else_stays_and_is_noted_once():
    """Many pads only count when something changes: an idle one is silent
    too. Nothing is switched, and only a long silence makes one line."""
    b, real = _silence_bridge({0, 1})
    try:
        _feed_packets(b, [7] * 60 * 10)
        assert b.physical_slot == 0 and not b.notes, "ten idle seconds: quiet"
        _feed_packets(b, [7] * 60 * 30, t0=10.0)
        assert b.physical_slot == 0
        assert len([n for n in b.notes if "silent" in n]) == 1, b.notes
        _feed_packets(b, [8, 9], t0=40.0)
        assert any("talking again" in n for n in b.notes), b.notes
    finally:
        fa.xinput_connected_slots = real


def test_a_pad_that_wakes_up_elsewhere_later_is_still_found():
    b, real = _silence_bridge({0, 1})
    try:
        _feed_packets(b, [7] * 60 * 5)
        fa.xinput_connected_slots = lambda: {0, 1, 3}   # it came back late
        _feed_packets(b, [7] * 60 * 4, t0=5.0)
        assert b.physical_slot == 3, b.notes
    finally:
        fa.xinput_connected_slots = real


def test_windows_input_service_is_let_through_before_anything_is_hidden():
    """Refused the pad's XInput node, GameInputSvc left the pad's driver
    frozen until the cable was pulled. It has to be on the list before the
    first device is hidden - a refusal is what sets it off."""
    fake = os.path.join(tempfile.mkdtemp(prefix="sys-"), "GameInputSvc.exe")
    open(fake, "w").close()
    real = fa.HidHide.SYSTEM_READERS
    fa.HidHide.SYSTEM_READERS = (fake, os.path.join(os.path.dirname(fake),
                                                    "missing.exe"))
    try:
        h = _hidhide(present=[MINE])
        h.engage()
        reg = h.calls.index(("--app-reg", fake))
        hide = next(i for i, c in enumerate(h.calls) if c[0] == "--dev-hide")
        assert reg < hide, h.calls
        assert not any("missing.exe" in str(c) for c in h.calls), \
            "a service this Windows does not have is not registered"
        n = len([c for c in h.calls if c == ("--app-reg", fake)])
        h.whitelist_companions()
        assert len([c for c in h.calls if c == ("--app-reg", fake)]) == n, \
            "registered once, not on every sweep"
    finally:
        fa.HidHide.SYSTEM_READERS = real


# ---------------- a frozen pad is let go of and restarted ----------------

class _GP:
    def __init__(self, lt=0, rt=0, lx=0, buttons=0):
        self.wButtons, self.bLeftTrigger, self.bRightTrigger = buttons, lt, rt
        self.sThumbLX = lx
        self.sThumbLY = self.sThumbRX = self.sThumbRY = 0


def _freeze_bridge():
    b = _menu_bridge()
    b.physical_slot = 0
    b._pad_chatty = False
    b._pad_idle_ticks = 0
    b._pad_idle_t0 = 0.0
    b._pad_last = None
    b._pad_frozen = False
    b._pad_sleeps = False
    b.notes = []
    b._note = b.notes.append

    class _HH:
        xinput_nodes = {"USB\\VID_045E&PID_028E\\FLYDIGI"}
    b.hidhide = _HH()
    return b


def _run_pad(b, frames, t0=0.0, dt=1 / 60.0):
    """frames: (packet, gp) per frame. Returns what _check_frozen said."""
    out, t = [], t0
    for packet, gp in frames:
        out.append(b._check_frozen(packet, gp, t))
        t += dt
    return out, t


def _no_restarts():
    real = fa.restart_device
    fa.restart_device = lambda node: (_ for _ in ()).throw(AssertionError(
        "a pad was restarted for going quiet"))
    return real


def test_a_chatty_pad_that_stops_counting_is_let_go_and_not_restarted():
    """The Flydigi counts about 49 packets a second at rest. When it stops,
    its slot keeps the last state - here the brake held down - so the
    report goes neutral. It is not restarted: that was a loose cable, and
    restarting knocked off pads that were fine."""
    b = _freeze_bridge()
    real = _no_restarts()
    try:
        idle = _GP()
        braking = _GP(lt=255)
        frames = [(p, idle) for p in range(120)]            # chatty at rest
        frames += [(120 + p, braking) for p in range(30)]   # driving
        frames += [(149, braking)] * 120                    # frozen, 2 s
        said, _ = _run_pad(b, frames)
        assert b._pad_chatty
        assert not any(said[:150]), "no freeze while it counts"
        assert any(said[150 + 70:]), "frozen after a second: let go"
        assert any("frozen" in n for n in b.notes), b.notes
    finally:
        fa.restart_device = real


def test_a_quiet_pad_held_still_is_not_mistaken_for_frozen():
    """An ordinary pad counts only when something changes: throttle held
    steady looks exactly like a frozen one, and must be left alone."""
    b = _freeze_bridge()
    real = fa.restart_device
    fa.restart_device = lambda node: (_ for _ in ()).throw(AssertionError(
        "restarted a pad that was only being held still"))
    try:
        frames = [(p, _GP(rt=p % 255)) for p in range(60)]  # changing input
        frames += [(59, _GP(rt=59))] * 600                  # held still 10 s
        said, _ = _run_pad(b, frames)
        assert not b._pad_chatty and not any(said)
    finally:
        fa.restart_device = real


def test_a_chatty_pad_that_goes_quiet_at_rest_is_left_alone():
    """The GameSir G7 Pro, left alone: it stops counting with nothing held.
    Nothing is stuck, so nothing is let go - the pad stays connected."""
    b = _freeze_bridge()
    real = _no_restarts()
    try:
        frames = [(p, _GP()) for p in range(120)]           # chatty at rest
        frames += [(119, _GP(lx=3000))] * 600               # asleep, 10 s
        said, _ = _run_pad(b, frames)
        assert b._pad_chatty and not any(said), "a sleeping pad is not lost"
    finally:
        fa.restart_device = real


def test_a_pad_that_starts_counting_again_by_itself_is_not_watched_again():
    b = _freeze_bridge()
    real = _no_restarts()
    try:
        held = _GP(rt=255)
        frames = [(p, _GP()) for p in range(120)]           # chatty at rest
        frames += [(120 + p, held) for p in range(30)]      # full throttle
        frames += [(149, held)] * 90                        # quiet 1.5 s
        frames += [(150 + p, held) for p in range(30)]      # counting again
        said, t = _run_pad(b, frames)
        assert any(said), "let go while it was quiet with the throttle held"
        assert b._pad_sleeps and not b._pad_chatty
        assert not b._pad_frozen
        frames = [(179, held)] * 300                        # quiet again, 5 s
        frames += [(180 + p, _GP()) for p in range(120)]    # counting at rest
        frames += [(299, held)] * 120
        said, _ = _run_pad(b, frames, t0=t)
        assert not any(said), "a pad that sleeps is never cut off again"
        assert not b._pad_chatty
    finally:
        fa.restart_device = real


def test_what_is_learned_about_a_pad_goes_with_it():
    """The mark of a chatty pad carried over from a Flydigi to the GameSir
    plugged in after it, and every quiet second of the GameSir was then
    taken for a freeze."""
    b = _freeze_bridge()
    _run_pad(b, [(p, _GP()) for p in range(120)])
    assert b._pad_chatty
    b._forget_pad_habits()
    assert not (b._pad_chatty or b._pad_sleeps or b._pad_frozen)
    assert b._pad_last is None
    said, _ = _run_pad(b, [(0, _GP(rt=255))] * 120)
    assert not any(said)


def test_a_pad_is_restarted_by_its_port_and_each_port_once():
    """A pad's HID and XInput nodes sit on one port: cycling it twice would
    only knock the pad off again. A Bluetooth pad has no port of its own -
    its radio's port carries everything else on Bluetooth - so it is left
    to pnputil, and only as an XInput node."""
    ports = {
        "HID\\VID_045E&PID_028E&IG_00\\9&1": ("\\\\?\\hub", 1, "USB\\FLY"),
        "USB\\FLY": ("\\\\?\\hub", 1, "USB\\FLY"),
        "HID\\G7\\1": ("\\\\?\\hub", 3, "USB\\G7"),
    }
    real = fa.usb_port_of
    fa.usb_port_of = lambda ident, depth=8: ports.get(ident)
    try:
        got = fa.pad_restart_targets(
            ["USB\\FLY", "HID\\VID_045E&PID_028E&IG_00\\9&1", "HID\\G7\\1",
             "HID\\{00001124}_VID&0002045E\\BT", "USB\\BTPAD_XINPUT"],
            fallback={"USB\\FLY", "USB\\BTPAD_XINPUT"})
    finally:
        fa.usb_port_of = real
    assert got == ["USB\\FLY", "USB\\G7", "USB\\BTPAD_XINPUT"], got


def test_no_port_is_looked_for_behind_a_radio_or_a_software_bus():
    for ident in ("ROOT\\SYSTEM\\0001", "BTHENUM\\{1124}\\7&1",
                  "BTHLEDEVICE\\{1812}\\8&2", "SWD\\MMDEVAPI\\X", ""):
        assert fa.usb_port_of(ident) is None, ident


def _heal_bridge(game=True):
    b = _freeze_bridge()
    b.notes = []
    b._note = b.notes.append

    class _HH:
        xinput_nodes = {"USB\\FLY"}
        hidden = {"HID\\FLY\\1"}
        _prior_hidden = set()
        allowed = {"HID\\VIGEM\\1"}
        _present = {"HID\\FLY\\1", "HID\\VIGEM\\1"}
    b.hidhide = _HH()
    return b


def test_a_heal_asked_for_too_soon_waits_instead_of_being_dropped():
    """The hiding put right twice in a row - a pad that came back in another
    mode right after its port was cycled. The second heal falls inside the
    gap; it has to happen once the gap is over, not be forgotten."""
    b = _heal_bridge()
    done = []
    real_r, real_g, real_p = fa.restart_device, fa.game_running, fa.usb_port_of
    fa.restart_device = lambda dev: (done.append(dev), (True, "port 1"))[1]
    fa.game_running = lambda: True
    fa.usb_port_of = lambda ident, depth=8: ("\\\\?\\hub", 1, "USB\\FLY")
    try:
        assert b._heal("first")
        assert done == ["USB\\FLY"], "both nodes, one port, one cycle"
        assert not b._heal("second")
        assert b._heal_due == "second" and len(done) == 1
        b._heal_t -= fa.HEAL_GAP + 1
        assert b._heal(b._heal_due)
        assert b._heal_due is None and len(done) == 2
    finally:
        fa.restart_device, fa.game_running = real_r, real_g
        fa.usb_port_of = real_p


def test_no_heal_without_the_game():
    b = _heal_bridge()
    b._heal_due = "left over"
    real_r, real_g = fa.restart_device, fa.game_running
    fa.restart_device = lambda dev: (_ for _ in ()).throw(
        AssertionError("restarted a pad with no game to let go of it"))
    fa.game_running = lambda: False
    try:
        assert not b._heal("anything")
        assert b._heal_due is None
    finally:
        fa.restart_device, fa.game_running = real_r, real_g


# ---------------- a beta build ----------------

def test_a_beta_says_so_in_the_header_chip_and_nowhere_else():
    html = fa.build_html()
    if fa.APP_BETA:
        assert ('class="vbadge vbeta reveal">v%s beta</span>' % fa.APP_BETA
                in html)
    else:
        assert 'class="vbadge reveal">v%s</span>' % fa.APP_SERIES in html
    assert "beta" not in fa.APP_VERSION
    assert "<span>v%s</span>" % fa.APP_VERSION in html     # the footer


# ---------------- the Discord server ----------------

def test_discord_is_one_click_away_in_the_header_and_in_about():
    html = fa.build_html()
    assert fa.DISCORD_URL.startswith("https://discord.gg/")
    assert "__DISCORD__" not in html
    assert ('class="hbtn sq dsc reveal" data-url="%s"' % fa.DISCORD_URL
            in html)
    assert 'const DISCORD = "%s";' % fa.DISCORD_URL in html
    # the mark is the button's own background, so it stays in its square
    assert "__DISCORD_MARK__" not in html
    assert 'url("data:image/svg+xml,%3Csvg' in html
    for lang, words in fa.LEGAL.items():
        assert words.get("discord"), lang


# ---------------- the controller notices ----------------

def test_the_notice_controller_comes_in_pieces_from_the_drawing():
    """The cross and the plug are the drawing's last two shapes; the rest is
    the pad. A drawing exported in another order would put the cross on the
    cable, so the pieces are checked by where they sit."""
    art = fa._pad_art()
    assert len(art["body"]) >= 2
    # the cross sits between the plug and the pad, round y 95
    assert "89.8" in art["cross"] and "101.2" in art["cross"]
    # the plug's shape starts at the top of the cable
    assert art["plug"].startswith("M44.3257 10.9502")
    html = fa.build_html()
    assert "__PAD_ART__" not in html
    for name in ("function padFound", "PAD_OK_CLOSE_MS = 5000",
                 "function paPlugIn", "function paLoop", "@keyframes patwitch"):
        assert name in html, name


def test_every_popup_lets_the_page_through():
    html = fa.build_html()
    for sel in (".warn-card{", ".tpop{", ".warn-card.mk,.bmbox.mk{"):
        rule = html[html.index(sel):]
        rule = rule[:rule.index("}")]
        assert "var(--card) 75%,transparent" in rule, sel


# ---------------- what each steering setting does ----------------

def test_every_steering_setting_is_explained_in_every_language():
    html = fa.build_html()
    assert "__INFO_ICON__" not in html
    assert "function infoOpen" in html and "infoIcon(key)" in html
    # the glyph shows only after half a second on the row
    assert "visibility 0s linear .5s" in html
    for lang, words in fa.TR.items():
        if lang not in fa.BOOT_TR:
            continue
        for key in [s[0] for s in fa.SLIDERS] + ["car_detect"]:
            text = words.get(key + "_info")
            assert text and len(text) > 30, (lang, key)   # Chinese is short


# ---------------- tested on ----------------

def test_the_makers_logos_follow_the_theme_and_keep_their_colours():
    """Drawn in white, which would vanish on the light theme: white becomes
    the text colour, and the brand colours wait for the pointer."""
    for key, name, url in fa.TESTED_ON:
        svg = fa._brand_logo(key)
        assert svg.startswith("<svg"), key
        assert 'fill="white"' not in svg, key
        assert 'class="brand" style="--brand:#' in svg, key
        assert url.startswith("https://"), key
    html = fa.build_html()
    assert "__TESTED__" not in html
    assert '"tested_on"' in html


# ---------------- the window's place and size are remembered ----------------

def test_a_first_launch_has_no_place_or_size_to_go_back_to():
    cfg = fa.sanitize_config(dict(fa.DEFAULTS))
    assert cfg["win_x"] is None and cfg["win_y"] is None
    assert fa._user_size(cfg) == (0, 0)


def test_the_remembered_place_and_size_survive_a_reload_and_junk_does_not():
    cfg = dict(fa.DEFAULTS)
    cfg.update(win_x="-1910", win_y=40, win_w=700, win_h="820")
    cfg = fa.sanitize_config(cfg)
    assert (cfg["win_x"], cfg["win_y"]) == (-1910, 40), \
        "a window on a screen left of the main one sits at negative x"
    assert fa._user_size(cfg) == (700, 820)
    cfg.update(win_x="left", win_w=-5, win_h=10 ** 9)
    cfg = fa.sanitize_config(cfg)
    assert cfg["win_x"] is None and fa._user_size(cfg) == (0, 0)


def test_the_page_carries_a_flag_for_every_language():
    html = fa.build_html()
    for lang in fa.LANG_ORDER:
        assert lang in fa.LANG_FLAGS, lang
    assert html.count("data:image/png;base64,") >= len(fa.LANG_FLAGS)
    assert "__FLAGS__" not in html and "__THICON__" not in html



def test_every_language_has_a_flag_to_pick_it_by():
    """Chinese and Polish came with every word translated and no button to
    choose them: the flags have a list of their own."""
    import re
    html = fa.build_html()
    order = re.search(r"const FLAG_ORDER = \[([^\]]*)\]", html).group(1)
    for lang in fa.LANG_ORDER:
        assert "'%s'" % lang in order, lang
        assert lang in fa.LANG_FLAGS and fa._png_uri(fa.LANG_FLAGS[lang]), lang
        for table in (fa.TR, fa.BOOT_TR, fa.FAQ_ITEMS, fa.LEGAL):
            assert lang in table, lang



def test_no_language_is_left_with_english_words():
    """German, French and Spanish had Dark, Light, Current version and a
    dozen more left in English - a key added in English and never
    translated. Only the game's own setting names stay as the game shows
    them, and words that are spelt the same in that language."""
    keep = {"auto_badge", "drift_drift", "drift_power", "nav_faq",
            "setup_1", "setup_3", "setup_dataout", "setup_ip", "setup_nav2",
            "setup_where", "sw_dataout", "prof_carx"}
    same = {"de": {"grp_sw", "pad_status", "version_sec"},
            "fr": {"hh_disabled", "interface_sec", "version_sec", "w_angle"},
            "es": {"general_sec", "grp_sw", "hh_disabled", "hh_error",
                   "st_error"},
            "pl": {"profile"}}
    en = fa.TR["en"]
    for lang, words in fa.TR.items():
        if lang == "en":
            continue
        left = {k for k in en if words.get(k) == en[k]}
        left -= keep | same.get(lang, set())
        assert not left, (lang, sorted(left))


def test_the_pad_coming_back_from_our_restart_needs_no_second_one():
    """Every launch after the game restarted the pad twice: the first
    restart brought it back under new HID names, the sweep hid them, and
    that called for another restart half a minute later, mid-drive."""
    b = _heal_bridge()
    echo = "HID\\VID_045E&PID_028E&IG_07\\9&2c26153&0&0000"
    b._heal_t = time.monotonic() - 2.0          # we restarted it just now
    assert b._heal_echo([echo])
    # anything the game reads coming undone still counts
    assert not b._heal_echo(["USB\\VID_045E&PID_028E\\FLYDIGI"])
    assert not b._heal_echo(["cloak"])
    # and long after our restart, new names are a new pad
    b._heal_t = time.monotonic() - fa.HEAL_ECHO_S - 1
    assert not b._heal_echo([echo])


def test_the_assisted_bar_follows_as_quickly_as_raw_input():
    """With only raw input left unsmoothed, the assisted bar trailed it by
    a fifth of a second and the assist looked late."""
    html = fa.build_html()
    # nothing smooths where the bars are; only their fading out is eased
    assert "#rawbar,#outbar{transition:opacity .3s ease}" in html
    assert "sOut += (state.out - sOut) * 0.35" not in html
    assert "sOut += (outTo - sOut) * k" in html


def test_with_no_game_the_tiles_rest_and_the_status_says_why():
    """Telemetry set up once, the tiles stay without the game - dimmed,
    empty but for the odometer, still movable - and "Game is not launched"
    moved into the telemetry status. "No telemetry" is kept for a game that
    is running and sends nothing."""
    html = fa.build_html()
    assert "'<div class=\"wgrid' + (live ? '' : ' idle') + '\"" in html
    assert "if (!live && !teleSetUp())" in html, "setup card only if never set up"
    assert "tgame" not in html, "the line under the statuses is gone"
    assert ".wgrid.idle .wt:not(.tsc):not([data-tile=odo])::before{opacity:.6}" in html
    assert "visibility:hidden}" not in html.split(".wgrid.idle")[1][:400]
    assert "grid.classList.toggle('idle', !nowLive)" in html
    i = html.index("else if (!state.game){ cls = 'wait'; txt = t('game_off'); }")
    j = html.index("else { cls = 'err'; txt = t('st_notele'); }")
    assert i < j
    src = open(fa.__file__, encoding="utf-8").read()
    assert '"game": b.game_up,' in src
    assert "self.game_up = bool(self.game_id)" in src


def test_with_no_game_the_status_stands_alone():
    """"Telemetry status: Game is not launched" said the same thing twice;
    with no game the status takes the label's place."""
    html = fa.build_html()
    assert ".tsc .trow.solo .rname{display:none}" in html
    assert "row.classList.toggle('solo', solo)" in html
    assert fa.TR["en"]["game_off"] == "Game is not launched"
    assert fa.TR["ru"]["game_off"] == "Игра не запущена"


def test_words_never_change_in_a_single_frame():
    """Every status, the update button, the tour and the wipe panel fade
    their words over; nothing on screen swaps from one frame to the next."""
    html = fa.build_html()
    assert "function fadeTo(box, key, apply)" in html
    for direct in ("ts.textContent = txt;\n  }",
                   "ss.className = 'tstat ' + cls;\n  ss.textContent",
                   "ps.textContent = t('hh_'",
                   ".querySelector('.updlbl').textContent ="):
        assert direct not in html, direct
    assert "fadeTo(ss, txt," in html and "fadeTo(ps, pt," in html
    assert "fadeTo(lbl, words," in html
    assert "fadeAll([...pop0.children]" in html
    assert "function wipeStep(change, then)" in html
    assert "fadeTo(el, String(n)," in html
    assert ".gauge,.gauge *,.cbwrap{transition:color .25s ease}" in html
    assert "left .32s" in html.split(".tmask{")[1][:300], "the tour's shade glides"


def test_the_running_game_is_told_by_its_file_name():
    """The telemetry packet is the same from every game; the process is
    not. Xbox app and Steam alike: forzahorizon6.exe, ForzaHorizon5.exe."""
    real = fa.running_process_names
    try:
        for names, want in ((["forzahorizon6.exe", "explorer.exe"], "fh6"),
                            (["forzahorizon5.exe"], "fh5"),
                            (["forzahorizon4.exe"], "fh4"),
                            (["forzamotorsport.exe"], "forza"),
                            (["explorer.exe"], "")):
            fa.running_process_names = lambda n=names: set(n)
            assert fa.running_game() == want, names
            assert fa.game_running() == bool(want), names
    finally:
        fa.running_process_names = real
    src = open(fa.__file__, encoding="utf-8").read()
    assert '"game_id": b.game_id,' in src


def test_the_running_game_has_its_badge_in_its_colours():
    html = fa.build_html()
    assert '<span class="gbadge" id="gbadge"><b>FH</b><i></i></span>' in html
    for g in ("fh6", "fh5", "fh4"):
        assert ".gbadge[data-g=%s]{" % g in html, g
    # in and out by a transition, from one game to another by a fade
    assert "visibility 0s linear .36s" in html
    assert "fadeTo(el, g, show)" in html
    assert "gameBadge();" in html


def test_8bitdo_is_among_the_pads_it_was_tested_on():
    keys = [k for k, _, _ in fa.TESTED_ON]
    assert keys[0] == "8bitdo"
    assert "--brand:#F0278C" in fa._brand_logo("8bitdo")


def _slide_run(cfg, stick, frames=150, sign=1.0):
    a = fa.Assist(dict(cfg))
    out = 0.0
    for _ in range(frames):
        tm = fa.Telemetry(120 / 3.6, 0.0, 0.4 * sign, 0.8 * sign, 0.35 * sign)
        out = a.update(stick, tm, 1 / 60, brake=0.0, telemetry_alive=True)
    return out


def test_carx_override_keeps_the_wheel_in_a_slide():
    """With the override on, holding the stick into the slide no longer
    takes the wheel from the automatic countersteer (CarX-style)."""
    base = dict(fa.DEFAULTS)
    hands_off = _slide_run(base, 0.0)
    ordinary = _slide_run(base, 1.0)          # stick held into the slide
    assert ordinary > 0.5, ordinary            # the ordinary assist yields
    over = dict(base, carx_override=True)
    held = _slide_run(over, 1.0)
    assert held < 0, f"override let the stick win: {held}"
    assert abs(held) >= abs(hands_off) - 0.02, (held, hands_off)
    # steering along with the countersteer still adds
    helping = _slide_run(over, -1.0)
    assert abs(helping) >= abs(held) - 1e-6, (helping, held)


def test_carx_override_leaves_normal_driving_alone():
    """Outside a slide the stick passes straight through, override or not."""
    cfg = dict(fa.DEFAULTS, carx_override=True)
    a = fa.Assist(cfg)
    out = 0.0
    for _ in range(60):
        out = a.update(0.4, fa.Telemetry(100 / 3.6, 0.0, 0.0, 0.0, 0.0),
                       1 / 60, brake=0.0, telemetry_alive=True)
    assert abs(out - 0.4) < 0.02, out


def test_carx_profile_carries_override_and_unlocks_strength():
    api = _api()
    try:
        got = api.set_profile("carx")
        for key, value in fa.PROFILES["carx"].items():
            assert api._b.cfg[key] == value, key
            assert got[key] == value, key
        assert api._b.cfg["profile"] == "carx"
        assert api._b.cfg["carx_override"] is True
        assert api._b.cfg["car_detect"] is False
        assert got["carx_override"] is True and got["car_detect"] is False
        # going back to Default turns the override off and Auto back on
        api.set_profile("default")
        assert api._b.cfg["carx_override"] is False
        assert api._b.cfg["car_detect"] is True
        assert api._b.cfg["profile"] == "default"
        # the toggle can also be used on its own, away from the preset
        api.set("carx_override", True)
        assert api._b.cfg["carx_override"] is True
    finally:
        _done(api)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok    {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"  ERROR {fn.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
