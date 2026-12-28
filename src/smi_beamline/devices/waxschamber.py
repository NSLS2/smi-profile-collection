
from ophyd import Device, EpicsSignal, Component as Cpt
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

# Read the pressure from the waxs chamber
class Sample_Chamber(Device):
    # Diagnostic classifications only; pump/vent plans retain their own setpoints.
    pumped_below = 5e-3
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
            "Pumped" if value < self.pumped_below else "INTERMEDIATE")
        return {"value": value, "units": units, "state": state}

    waxs = Cpt(EpicsSignal, "XF:12IDC-VA:2{Det:300KW-TCG:7}P:Raw-I")  # Change PVs
    maxs = Cpt(EpicsSignal, "XF:12IDC-VA:2{B1:WAXS-TCG:9}P:Raw-I")  # Change PVs

    svent_valve = Cpt(Valve, 'XF:12IDC-VA:2{Det:300KW-VVSoft:WAXS}')
    fvent_valve = Cpt(Valve, 'XF:12IDC-VA:2{Det:300KW-VV:WAXS}')
    air_valve = Cpt(Valve, 'XF:12IDC-PU{Air-Vlv:Supply}')
    N2_valve = Cpt(Valve, 'XF:12IDC-PU{N2-Vlv:Supply}')
    turbo_valve = Cpt(Valve, 'XF:12IDC-VA:2{Det:300KW-IV:1}')
    turbo_cooling_valve = Cpt(Valve, 'XF:12IDC-PU{PCHW-Vlv:Supply}')
    turbo_enable = Cpt(EpicsSignal, 'XF:12IDC-VA:2{Det:300KW-TMP:1}OnOff',put_complete=False)
    det_power = Cpt(EpicsSignal, 'XF:12ID-EPS{PLC}DetOutlet-Cmd',put_complete=False)
    vent_safe = Cpt(EpicsSignal, 'XF:12ID2-ES{AutoBleed}Plus-Cmd',put_complete=False,string=True)

    waxs_saxs_valve = Cpt(Valve, 'XF:12IDC-VA:2{Det:1M-GV:7}')
    upstream_valve = Cpt(Valve, 'XF:12IDC-VA:2{Mir:BDM-GV:6}')


# evacuate procedure from css
# soft vent valve close         XF:12IDC-VA:2{Det:300KW-VVSoft:WAXS}Cmd:Cls-Cmd - 1     timeout 10
# full vent valve close         XF:12IDC-VA:2{Det:300KW-VV:WAXS}Cmd:Cls-Cmd     - 1     timeout 10
# air supply close              XF:12IDC-PU{Air-Vlv:Supply}Cmd:Cls-Cmd          - 1     timeout 10
# N2 supply close               XF:12IDC-PU{N2-Vlv:Supply}Cmd:Cls-Cmd           - 1     timeout 10
# pump port open                XF:12IDC-VA:2{Det:300KW-IV:1}Cmd:Opn-Cmd        - 1     timeout 10
# pump cooling water valve      XF:12IDC-PU{PCHW-Vlv:Supply}Cmd:Opn-Cmd         - 1     timeout 10
# turbo pump on                 XF:12IDC-VA:2{Det:300KW-TMP:1}OnOff             - 1     timeout 10
# detector power enable         XF:12ID-EPS{PLC}DetOutlet-Cmd                   - 1     timeout 10
