
from ophyd import Device, EpicsSignal, EpicsSignalRO, Component as Cpt
# Use the unified, polarity-aware TwoButtonShutter (a thin SMI subclass of the maintained
# nslsii one) so every valve shares one implementation and can declare per-valve actuation
# polarity if needed.  (Previously this imported nslsii's directly while shutter.py had its own
# divergent copy.)
from .shutter import TwoButtonShutter
from .status import CHAMBER_STATUS, finite_number, read_signal as _read_signal

def gauge_torr(raw):
    """Pressure in torr from a gauge's text, including its under- and over-range forms."""
    text = str(raw).strip()
    if text.startswith("LO"):  # LO<E-03: below range
        return 1e-3
    value = float(text.lstrip("<>"))  # >1.0E+03: above range
    return finite_number(value)


class Valve(TwoButtonShutter):
    def stop(self,*,success=False):
        ...

class GateValve(Valve):
    """A valve that the equipment protection lets open only when both of its sides are OK."""
    us_ok = Cpt(EpicsSignalRO, "Sts:US_Intlk-Sts")  # 1: OK, 0: Interlocked
    ds_ok = Cpt(EpicsSignalRO, "Sts:DS_Intlk-Sts")


class VacuumLatch(Device):
    """Relay 9 of a gauge in the vacuum IOC: set below its setpoint (torr), cleared again above its hysteresis."""
    status = Cpt(EpicsSignalRO, "Sts:Rly9-Sts")  # 1: SET
    torr = Cpt(EpicsSignal, "P:Rly9-RB", write_pv="P:Rly9-SP")


# Read the pressure from the waxs chamber
class Sample_Chamber(Device):
    # Pumped is what the vacuum IOC says: relay 9 of each gauge latches below its setpoint, which is changed there.
    status_description = CHAMBER_STATUS
    vented_above = 7e2

    def pressure_state(self, axis, *, read_signal=_read_signal):
        """Return raw pressure, units, and a diagnostic state without writing."""
        if axis not in ("waxs", "maxs"):
            raise ValueError(f"Unknown chamber pressure axis: {axis}")
        signal = getattr(self, axis)
        raw = read_signal(signal)
        units = signal.metadata.get("units") or "raw"
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return {"value": raw, "units": units, "state": "UNKNOWN"}
        value = finite_number(value)
        state = "Vented" if value > self.vented_above else (
            "Pumped" if read_signal(getattr(self, axis + "_latch").status) == 1 else "INTERMEDIATE")
        return {"value": value, "units": units, "state": state}

    waxs = Cpt(EpicsSignal, "XF:12IDC-VA:2{Det:300KW-TCG:7}P:Raw-I")  # Change PVs
    maxs = Cpt(EpicsSignal, "XF:12IDC-VA:2{B1:WAXS-TCG:9}P:Raw-I")  # Change PVs

    waxs_latch = Cpt(VacuumLatch, "XF:12IDC-VA:2{Det:300KW-TCG:7}")
    maxs_latch = Cpt(VacuumLatch, "XF:12IDC-VA:2{B1:WAXS-TCG:9}")

    svent_valve = Cpt(Valve, 'XF:12IDC-VA:2{Det:300KW-VVSoft:WAXS}')
    fvent_valve = Cpt(Valve, 'XF:12IDC-VA:2{Det:300KW-VV:WAXS}')
    air_valve = Cpt(Valve, 'XF:12IDC-PU{Air-Vlv:Supply}')
    N2_valve = Cpt(Valve, 'XF:12IDC-PU{N2-Vlv:Supply}')
    turbo_valve = Cpt(Valve, 'XF:12IDC-VA:2{Det:300KW-IV:1}')
    turbo_cooling_valve = Cpt(Valve, 'XF:12IDC-PU{PCHW-Vlv:Supply}')
    turbo_enable = Cpt(EpicsSignal, 'XF:12IDC-VA:2{Det:300KW-TMP:1}OnOff',put_complete=False)
    det_power = Cpt(EpicsSignal, 'XF:12ID-EPS{PLC}DetOutlet-Cmd',put_complete=False)
    det_power_on = Cpt(EpicsSignalRO, 'XF:12ID-EPS{PLC}DetOutlet-Sts')  # 1: On; the equipment protection decides
    vent_safe = Cpt(EpicsSignal, 'XF:12ID2-ES{AutoBleed}Plus-Cmd',put_complete=False,string=True)

    waxs_saxs_valve = Cpt(GateValve, 'XF:12IDC-VA:2{Det:1M-GV:7}')
    upstream_valve = Cpt(GateValve, 'XF:12IDC-VA:2{Mir:BDM-GV:6}')


# evacuate procedure from css
# soft vent valve close         XF:12IDC-VA:2{Det:300KW-VVSoft:WAXS}Cmd:Cls-Cmd - 1     timeout 10
# full vent valve close         XF:12IDC-VA:2{Det:300KW-VV:WAXS}Cmd:Cls-Cmd     - 1     timeout 10
# air supply close              XF:12IDC-PU{Air-Vlv:Supply}Cmd:Cls-Cmd          - 1     timeout 10
# N2 supply close               XF:12IDC-PU{N2-Vlv:Supply}Cmd:Cls-Cmd           - 1     timeout 10
# pump port open                XF:12IDC-VA:2{Det:300KW-IV:1}Cmd:Opn-Cmd        - 1     timeout 10
# pump cooling water valve      XF:12IDC-PU{PCHW-Vlv:Supply}Cmd:Opn-Cmd         - 1     timeout 10
# turbo pump on                 XF:12IDC-VA:2{Det:300KW-TMP:1}OnOff             - 1     timeout 10
# detector power enable         XF:12ID-EPS{PLC}DetOutlet-Cmd                   - 1     timeout 10
