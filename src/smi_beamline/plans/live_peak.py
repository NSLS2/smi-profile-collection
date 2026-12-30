"""Publish the peak analysis of every finished scan of one motor, for the Alignment page of Finch and smi-acquire.

The analysis is ``smi_plans.analysis.LivePF``; it goes to Redis db 3, ``swaxsconfig:alignment.pf.live``. Nothing here can
stop or delay a scan: the fit runs in a thread after the run has ended, and a failure is only printed.
"""

import threading

PLANS = ('scan', 'rel_scan')
LEAST = 5  # points
# The column to look at. Area detectors use their first region (``_stats1_total``), the direct or reflected beam.
COLUMNS = {'xbpm2': '_sumX', 'xbpm3': '_sumX', 'pin_diode': '_current2_mean_value'}


class PeakPublisher:
    def __init__(self, client, make=None):
        self.client, self.make, self.live, self.thread = client, make, None, None

    def __call__(self, name, doc):
        try:
            if name == 'start':
                self.live = self.begin(doc)
            if self.live is None:
                return
            if name != 'stop':
                return self.live(name, doc)
            live, self.live = self.live, None
            self.thread = threading.Thread(target=self.finish, args=(live, doc), name='peak-analysis', daemon=True)
            self.thread.start()
        except Exception as exc:
            self.live = None
            print(f'(no peak analysis: {type(exc).__name__}: {exc})')

    def begin(self, start):
        motors, detectors = start.get('motors') or [], start.get('detectors') or []
        if (start.get('plan_name') not in PLANS or not motors or motors[0] == 'energy' or not detectors
                or (start.get('num_points') or 0) < LEAST):
            return None
        if self.make is None:
            from smi_plans.analysis import LivePF as make
        else:
            make = self.make
        # One analysis at the end: ``every`` is never reached.
        return make(suffix=COLUMNS.get(detectors[0], 'default'), min_points=LEAST, every=10**9,
                    publish_client=self.client, print_summary=False)

    @staticmethod
    def finish(live, doc):
        try:
            live('stop', doc)
        except Exception as exc:
            print(f'(no peak analysis: {type(exc).__name__}: {exc})')
