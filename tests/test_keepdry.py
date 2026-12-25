"""State-machine tests for the keep-dry part of the printer-monitor add-on.

The tests import it read-only and exercise _keep_update / _keep_tick with a fake
printer status and a fake gcode sender.
"""
from __future__ import annotations

import importlib.util
import os
import tempfile
import time

import pytest

ADDON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "addon", "server.py")


@pytest.fixture(scope="module")
def srv():
    os.environ["PM_DATA_DIR"] = tempfile.mkdtemp(prefix="pmtest-")
    spec = importlib.util.spec_from_file_location("pm_server", ADDON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _qidi(dry=0, end=0, state="standby", online=True, ready=True,
          inserted=None, roll=False, hum=50, loaded=False):
    return {
        "online": online, "state": state, "klipperReady": ready,
        "box": {
            "online": online, "dry_state": dry, "end_time": end,
            "box_inserted": inserted if inserted is not None else [1, 0, 0, 0],
            "drying_roll": roll, "humidity": hum, "loaded": loaded,
        },
    }


@pytest.fixture
def rig(srv, monkeypatch):
    srv._keep.update({"enabled": False, "armed": False, "temp": 45, "hours": 1,
                      "busy_until": 0.0, "saw_dry": False, "last_restart_at": 0.0,
                      "last_msg": "", "boot_check": False,
                      "hum_on": 40, "hum_off": 15, "own_run": False, "own_since": 0.0, "last_off_at": 0.0})
    srv._keep.update(srv._KEEP_CYCLE)
    sent = []
    fresh = {"q": _qidi()}

    def fake_qidi_status():
        return fresh["q"]

    def fake_gcode(script):
        sent.append(script)
        return True, "ok"

    monkeypatch.setattr(srv, "qidi_status", fake_qidi_status)
    monkeypatch.setattr(srv, "_qidi_gcode", fake_gcode)
    monkeypatch.setattr(srv, "_box_busy_fresh", lambda: False)
    monkeypatch.setattr(srv, "_emit_alert", lambda *a, **k: None)

    def set_status(dry=0, end=0, **kw):
        q = _qidi(dry=dry, end=end, **kw)
        fresh["q"] = q
        srv._status_cache = {"qidi": q, "h3c": {}}
        srv._status_time = time.time()
        return q

    return srv, sent, set_status


def arm(srv, **kw):
    srv._keep_update(dict({"enabled": True, "armed": True, "temp": 45, "hours": 12}, **kw))


START = "BOX_START_DRYING BOX=1 TIME=12 TEMP=45"
STOP = "BOX_STOP_DRYING BOX=1"


class Sim:
    """Runs _keep_tick every 2 s against a scripted printer on a fake clock."""

    def __init__(self, srv, monkeypatch):
        self.srv, self.now, self.sent, self.alerts = srv, 1e9, [], []
        self.reply, self.works = (True, "ok"), True

        class Clock:
            time = staticmethod(lambda: self.now)
        monkeypatch.setattr(srv, "time", Clock)
        monkeypatch.setattr(srv, "qidi_status", lambda: self.q)
        monkeypatch.setattr(srv, "_box_busy_fresh", lambda: False)
        monkeypatch.setattr(srv, "_emit_alert", lambda *a, **k: self.alerts.append(a[4]))
        monkeypatch.setattr(srv, "_qidi_gcode", self._gcode)
        self.kw = {}
        self.set(hum=20)

    def _gcode(self, script):
        self.sent.append(script)
        if self.works:
            self.set(dry=1, end=720) if "START" in script else self.set(dry=0, end=0)
        return self.reply

    def set(self, box_online=True, **kw):
        self.kw.update(kw)
        self.q = _qidi(**self.kw)
        self.q["box"]["online"] = box_online

    def run(self, seconds):
        for _ in range(int(seconds) // 2):
            self.srv._status_cache, self.srv._status_time = {"qidi": self.q, "h3c": {}}, self.now
            self.srv._keep_tick()
            self.now += 2

    @property
    def armed(self):
        return self.srv._keep["armed"]


@pytest.fixture
def sim(rig, srv, monkeypatch):
    return Sim(srv, monkeypatch)


def heating(sim):
    """Keep-dry has switched the heat on by itself."""
    arm(sim.srv)
    sim.set(hum=45)
    sim.run(10)
    assert sim.sent == [START]


# ---- humidity control

def test_heats_at_the_upper_level_only(sim):
    arm(sim.srv)
    sim.set(hum=39)
    sim.run(600)
    assert sim.sent == [] and sim.armed
    sim.set(hum=40)
    sim.run(10)
    assert sim.sent == [START]


def test_stops_at_the_lower_level_after_the_minimum_time(sim):
    heating(sim)
    sim.set(hum=9)               # warm air alone lowers the reading at once
    sim.run(3500)
    assert sim.sent == [START]
    sim.run(120)
    assert sim.sent == [START, STOP] and sim.armed


def test_keeps_heating_above_the_lower_level(sim):
    heating(sim)
    sim.set(hum=16)
    sim.run(3 * 3600)
    assert sim.sent == [START]


def test_repeats_but_rests_between_runs(sim):
    heating(sim)
    sim.set(hum=9)
    sim.run(3700)
    sim.set(hum=60)
    sim.run(1500)
    assert sim.sent == [START, STOP]
    sim.run(400)
    assert sim.sent == [START, STOP, START] and sim.armed and sim.alerts == []


def test_custom_levels(sim):
    arm(sim.srv, hum_on=30, hum_off=10)
    sim.set(hum=31)
    sim.run(10)
    sim.set(hum=11)
    sim.run(4000)
    assert sim.sent == [START]
    sim.set(hum=10)
    sim.run(10)
    assert sim.sent == [START, STOP]


@pytest.mark.parametrize("hum", [None, 0, -1, 150, "x"])
def test_bad_sensor_reading_never_heats(sim, hum):
    arm(sim.srv)
    sim.set(hum=hum)
    sim.run(600)
    assert sim.sent == [] and sim.armed


def test_two_runs_without_reaching_the_level_give_up(sim):
    heating(sim)
    for _ in range(2):
        sim.set(hum=45, end=1)
        sim.run(10)
        sim.set(dry=0, end=0)    # timer ran out
        sim.run(2000)
    assert sim.sent == [START, START] and not sim.armed
    assert "lid" in sim.alerts[0]


# ---- the user's own drying run

def test_user_run_finishes_its_time_then_keeps_dry(sim):
    sim.set(dry=1, end=300, hum=9)
    arm(sim.srv)
    sim.run(3 * 3600)
    assert sim.sent == []        # not cut short by a low reading
    sim.set(end=1)
    sim.run(10)
    sim.set(dry=0, end=0, hum=45)
    sim.run(1500)
    assert sim.sent == [] and sim.armed
    sim.run(400)
    assert sim.sent == [START]


def test_user_stop_switches_keep_dry_off_quietly(sim):
    arm(sim.srv)
    sim.set(dry=1, end=30)
    sim.run(10)
    sim.set(dry=0, end=0)
    sim.run(4000)
    assert not sim.armed and sim.alerts == [] and sim.sent == []


def test_user_stop_of_a_keep_dry_run_switches_it_off(sim):
    heating(sim)
    sim.run(60)
    sim.set(dry=0, end=0)
    sim.run(4000)
    assert not sim.armed and sim.sent == [START]


def test_stop_line_in_the_log(sim):
    heating(sim)
    sim.set(hum=9)
    sim.run(3610)
    assert sim.sent == [START, STOP]
    sim.srv._keep_log_stop()     # the line caused by our own STOP
    assert sim.armed
    sim.srv._keep_log_stop()     # a second one is the user's
    assert not sim.armed


# ---- slots only matter with rotation

@pytest.mark.parametrize("ins", [[0, 0, 0, 0], [1, 1, 1, 1]])
def test_slots_are_ignored_without_rotation(sim, ins):
    arm(sim.srv)
    sim.set(hum=45, inserted=ins, loaded=True)
    sim.run(10)
    assert sim.sent == [START]


def test_rotation_runs_when_nothing_is_loaded(sim):
    arm(sim.srv)
    sim.set(hum=45, roll=True, inserted=[0, 0, 0, 0])
    sim.run(10)
    assert sim.sent == [START]


@pytest.mark.parametrize("kw", [
    {"roll": True, "inserted": [0, 1, 0, 0]}, {"roll": True, "inserted": [0, None, 0, 0]},
    {"roll": True, "inserted": []}, {"roll": True, "inserted": [0, 0, 0, 0], "loaded": True},
    {"roll": True, "inserted": [0, 0, 0, 0], "loaded": None}, {"roll": None},
])
def test_rotation_with_loaded_filament_waits(sim, kw):
    arm(sim.srv)
    sim.set(hum=45, **kw)
    sim.run(4 * 3600)
    assert sim.sent == [] and sim.armed and "rotation" in sim.srv._keep["last_msg"]
    sim.set(roll=False)
    sim.run(20)
    assert sim.sent == [START]


# ---- waiting, faults, restarts of the add-on

@pytest.mark.parametrize("kw", [{"state": "printing"}, {"state": "paused"}, {"ready": False},
                                {"online": False}, {"box_online": False}])
def test_waits_and_carries_on(sim, kw):
    arm(sim.srv)
    sim.set(hum=45, **kw)
    sim.run(4 * 3600)
    assert sim.sent == [] and sim.armed
    sim.set(hum=45, state="standby", ready=True, online=True)
    sim.run(20)
    assert sim.sent == [START]


def test_busy_box_waits(sim, monkeypatch):
    monkeypatch.setattr(sim.srv, "_box_busy_fresh", lambda: True)
    arm(sim.srv)
    sim.set(hum=45)
    sim.run(600)
    assert sim.sent == [] and sim.armed


def test_klipper_fault_while_heating_switches_off(sim):
    heating(sim)
    sim.run(10)
    sim.set(ready=False)
    sim.run(10)
    assert not sim.armed and sim.alerts


def test_disarm_between_check_and_send_blocks_send(sim, monkeypatch):
    arm(sim.srv)
    sim.set(hum=45)

    def disarm_now():
        sim.srv._keep["armed"] = False
        return sim.q
    monkeypatch.setattr(sim.srv, "qidi_status", disarm_now)
    sim.run(10)
    assert sim.sent == []


def test_start_without_effect_gives_up_after_three(sim):
    sim.works = False
    arm(sim.srv)
    sim.set(hum=45)
    sim.run(600)
    assert len(sim.sent) == 3 and not sim.armed and len(sim.alerts) == 1


def test_timed_out_start_is_not_repeated(sim):
    sim.works, sim.reply = False, (None, "timed out")
    arm(sim.srv)
    sim.set(hum=45)
    sim.run(1200)
    assert len(sim.sent) == 1 and not sim.armed and "may still" in sim.alerts[0]


def test_timed_out_start_that_did_run_keeps_going(sim):
    sim.works, sim.reply = False, (None, "timed out")
    arm(sim.srv)
    sim.set(hum=45)
    sim.run(60)
    sim.set(dry=1, end=720)
    sim.run(600)
    assert len(sim.sent) == 1 and sim.armed and sim.srv._keep["own_run"]


def test_refused_stop_is_repeated(sim):
    heating(sim)
    sim.run(3700)
    sim.works, sim.reply = False, (False, "busy")
    sim.set(hum=9)
    sim.run(40)
    assert sim.sent == [START, STOP, STOP] and sim.armed
    sim.works, sim.reply = True, (True, "ok")
    sim.run(60)
    sim.run(60)
    assert sim.q["box"]["dry_state"] == 0 and sim.armed


def test_lost_contact_while_heating_alerts(sim):
    heating(sim)
    sim.run(10)
    sim.now += 300
    sim.set(dry=0, end=0)
    sim.run(10)
    assert not sim.armed and sim.alerts


def test_addon_restart(sim):
    srv = sim.srv
    arm(srv)                     # idle and watching: carries on
    srv._keep_load()
    sim.run(20)
    assert sim.armed
    sim.set(hum=45)
    sim.run(10)
    sim.set(hum=9)
    sim.run(1800)
    srv._keep_load()             # heating: the minimum time keeps counting
    sim.run(1700)
    assert sim.sent == [START] and sim.armed
    sim.run(200)
    assert sim.sent == [START, STOP] and sim.armed
    sim.run(1900)
    sim.set(hum=45)
    sim.run(10)
    srv._keep_load()             # stopped while the add-on was down
    sim.set(dry=0, end=0)
    sim.run(20)
    assert not sim.armed


# ---- settings

def test_loaded_flag_from_printer_status(srv):
    def loaded(slot, sensor):
        st = {"box_extras": {"loaded_slot": slot, "boxes": [{"box_inserted_0": 0}]}}
        if sensor is not None:
            st["filament_switch_sensor filament_switch_sensor"] = {"filament_detected": sensor}
        return srv._qidi_box_extras(st)["box"]
    assert loaded("slot16", False)["loaded"] is False
    assert loaded("slot2", False)["loaded"] is True
    assert loaded("slot16", True)["loaded"] is True
    assert loaded("slot16", None)["loaded"] is None
    assert loaded("slot16", False)["box_inserted"] == [0, None, None, None]


def test_validation_rejects_bad_values_without_mutation(rig):
    srv, _, _ = rig
    before = dict(srv._keep)
    for body in ({"temp": 99}, {"enabled": "false"}, {"temp": True}, {"hours": 0}, {"hum_on": True},
                 {"hum_on": 95}, {"hum_off": 1}, {"hum_on": 20}, {"hum_off": 35}, {"hum_on": "x"},
                 {"enabled": False, "armed": True}):
        with pytest.raises(ValueError):
            srv._keep_update(body)
    assert srv._keep == before


def test_level_change_does_not_disturb_a_run(sim):
    heating(sim)
    sim.srv._keep_update({"hum_on": 50, "hum_off": 20})
    pub = sim.srv._keep_public()
    assert (pub["hum_on"], pub["hum_off"], pub["armed"]) == (50, 20, True)
    assert sim.srv._keep["own_run"]


def test_save_failure_rolls_back(rig, monkeypatch):
    srv, _, _ = rig
    monkeypatch.setattr(srv, "_keep_save_locked", lambda: False)
    with pytest.raises(RuntimeError):
        srv._keep_update({"temp": 60, "hours": 5, "hum_on": 60})
    assert (srv._keep["temp"], srv._keep["hours"], srv._keep["hum_on"]) == (45, 1, 40)
