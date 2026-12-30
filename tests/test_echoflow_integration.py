import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import streamlit as st
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "signal_processingV2"))

from cloud.supabase_gateway import upload_reading
from predict_leak import prob_of, train
from telemetry import Publisher, channel_rms, percent_change


class EchoFlowIntegrationTests(unittest.TestCase):
    def test_bundled_model_and_display_values(self):
        waveform = (np.sin(np.arange(8000) * (2 * np.pi * 500 / 8000)) * 2000)
        sample = 32768 + np.asarray(waveform[:, None] * np.ones((1, 4)), dtype=np.int32)
        self.assertTrue(0 <= prob_of(sample, 8000, train()) <= 1)
        rms = channel_rms(np.array([[8, 8, 8, 8], [12, 12, 12, 12]]))
        np.testing.assert_allclose(percent_change(rms, [1, 2, 4, 2]), [100, 0, -50, 0])
        self.assertEqual(percent_change(rms, None), (None,) * 4)

    def test_publisher_writes_only_four_mics_and_decision(self):
        backend = Mock()
        worker = Publisher(lambda **row: upload_reading(backend, device_id="EchoFlow-01", **row))
        worker.publish("Potential Leak", (140, 120, 120, 50))
        worker.close()
        inserted = backend.table.return_value.insert.call_args
        self.assertEqual(backend.table.call_args.args[0], "sensor_readings")
        self.assertEqual(inserted.kwargs, {"returning": "minimal"})
        row = inserted.args[0]
        self.assertEqual(row["status"], "Potential Leak")
        self.assertEqual(row["mic1"], 140)
        self.assertNotIn("vibration", row)

    def dashboard(self, rows, placement=None):
        class Query:
            def select(self, columns):
                if "vibration" in columns:
                    raise AssertionError("legacy field requested")
                return self

            def eq(self, *args):
                if args != ("device_id", "EchoFlow-01"):
                    raise AssertionError("unexpected device")
                return self

            def gte(self, *_): return self
            def lte(self, *_): return self
            def order(self, *_, **__): return self
            def limit(self, *_): return self
            def execute(self): return SimpleNamespace(data=rows)

        app = AppTest.from_file(str(ROOT / "dashboard/app.py"))
        st.cache_resource.clear()
        app.secrets["SUPABASE_URL"] = "https://local-fixture.invalid"
        app.secrets["SUPABASE_KEY"] = "synthetic"
        if placement is not None:
            app.secrets["ECHOFLOW_MIC_SIDES"] = placement
        fake = SimpleNamespace(create_client=lambda *_: SimpleNamespace(table=lambda _: Query()))
        with patch.dict(sys.modules, {"supabase": fake}):
            app.run(timeout=20)
        self.assertFalse(app.exception)
        output = " ".join(m.value for m in app.markdown)
        self.assertNotIn("×", output)
        return app, output

    def test_dashboard_alert_and_calibrated_percentages(self):
        now = datetime.now(timezone.utc)
        rows = [dict(id=1, created_at=(now - timedelta(seconds=4)).isoformat(), status="Normal",
                     mic1=0, mic2=0, mic3=0, mic4=0),
                dict(id=2, created_at=(now - timedelta(seconds=2)).isoformat(), status="Potential Leak",
                     mic1=140, mic2=120, mic3=120, mic4=50)]
        app, output = self.dashboard(rows)
        self.assertIn("Possible leak", output)
        self.assertIn("+140%", output)
        self.assertEqual(len(app.get("plotly_chart")), 1)

    def test_empty_dashboard_never_reports_normal(self):
        app, output = self.dashboard([])
        self.assertIn("No recent decision", output)
        self.assertNotIn("Normal operation", output)
        self.assertTrue(app.info)

    def test_likely_side_only_when_mapped_and_consistent(self):
        now = datetime.now(timezone.utc)
        rows = [
            dict(id=i, created_at=(now - timedelta(seconds=4-i)).isoformat(),
                 status="Potential Leak", mic1=15, mic2=140, mic3=10, mic4=20)
            for i in range(3)
        ]
        mapping = ["left", "right", "front", "rear"]
        _, mapped = self.dashboard(rows, mapping)
        self.assertIn("Possible leak on the right side", mapped)
        _, unmapped = self.dashboard(rows)
        self.assertNotIn("side</h1>", unmapped)
        rows[-1]["mic1"] = 136
        _, ambiguous = self.dashboard(rows, mapping)
        self.assertIn("Possible leak</h1>", ambiguous)
        self.assertNotIn("side</h1>", ambiguous)


if __name__ == "__main__":
    unittest.main()
