import unittest

from narration_pause import pause_frames


class PauseTests(unittest.TestCase):
    def test_adds_only_missing_time_and_accounts_for_speed(self):
        before = [2000] + [0] * 36
        after = [0] * 35 + [-2000]
        self.assertEqual(pause_frames(before, after, 1000, 1.1, intro=True), 512)
        self.assertEqual(pause_frames(before, after, 1000, 1.0), 269)

    def test_no_padding_on_an_already_long_pause(self):
        self.assertEqual(pause_frames([1000] + [5] * 400, [4] * 250 + [-1000],
                                      1000, 1.1, intro=True), 0)

    def test_internal_silence_not_counted(self):
        self.assertEqual(pause_frames([0] * 500 + [-32768], [600, 0, 0], 24000, 1.1), 8976)
        self.assertEqual(pause_frames([], [600], 24000, 1.1), 0)
        with self.assertRaises(ValueError):
            pause_frames([0], [0], 0, 1.1)
