import unittest

from motedeck import chromecast_client


def make_client(trace_enabled):
    return chromecast_client.Client(
        "a" * 64,
        mode="detect",
        on_edge=lambda edge: None,
        trace_enabled=trace_enabled,
    )


def evidence_event():
    return {"seq": 7, "record": {"kind": "sample", "value": 1}}


class EvidenceTraceGateTests(unittest.TestCase):
    def test_disabled_trace_does_not_log_evidence(self):
        client = make_client(False)
        with self.assertNoLogs("motedeck", level="INFO"):
            client._observe_evidence(evidence_event())

    def test_enabled_trace_logs_evidence(self):
        client = make_client(True)
        with self.assertLogs("motedeck", level="INFO") as captured:
            client._observe_evidence(evidence_event())
        self.assertIn("Chromecast evidence", captured.output[0])

    def test_callable_trace_flag_is_read_live(self):
        state = {"enabled": False}
        client = make_client(lambda: state["enabled"])
        with self.assertNoLogs("motedeck", level="INFO"):
            client._observe_evidence(evidence_event())
        state["enabled"] = True
        with self.assertLogs("motedeck", level="INFO"):
            client._observe_evidence(evidence_event())


class StaleVoiceEventTests(unittest.TestCase):
    NOW = 100.0

    def check(self, kind, age):
        return chromecast_client.stale_voice_event({"event": kind, "time": self.NOW - age}, self.NOW)

    def test_late_audio_and_probe_are_dropped(self):
        for kind in ("audio", "probe"):
            with self.subTest(kind=kind):
                self.assertEqual(self.check(kind, 1.5), (True, True))

    def test_late_control_events_are_still_delivered(self):
        # 丢掉迟到的 host_stop 会让语音快捷键一直按住，接收端卡在 blocked。
        for kind in ("host_start", "host_stop", "state", "control", "available", "mic", "tap", "lifecycle"):
            with self.subTest(kind=kind):
                self.assertEqual(self.check(kind, 1.5), (True, False))

    def test_fresh_events_are_not_stale(self):
        for kind in ("audio", "host_stop"):
            for age in (0.0, 0.9, -0.05):
                with self.subTest(kind=kind, age=age):
                    self.assertEqual(self.check(kind, age), (False, False))

    def test_events_from_the_future_count_as_stale(self):
        self.assertEqual(self.check("audio", -0.5), (True, True))
        self.assertEqual(self.check("host_stop", -0.5), (True, False))


if __name__ == "__main__":
    unittest.main()
