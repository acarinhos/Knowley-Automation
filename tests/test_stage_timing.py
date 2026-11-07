import unittest

from core import stage_timing


class StageTimingTest(unittest.TestCase):
    def test_accumulates_per_stage_and_resets(self):
        stage_timing.reset()
        for _ in range(2):
            with stage_timing.stage("translate"):
                pass
        with self.assertRaises(ValueError):
            with stage_timing.stage("save"):
                raise ValueError
        snap = stage_timing.snapshot()
        self.assertEqual(set(snap), {"translate", "save"})
        stage_timing.reset()
        self.assertEqual(stage_timing.snapshot(), {})


if __name__ == "__main__":
    unittest.main()
