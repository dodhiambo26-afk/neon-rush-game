import unittest

from race_engine import XorShift32, simulate_race


class DeterministicRaceTests(unittest.TestCase):
    def test_same_seed_and_inputs_produce_same_result(self):
        inputs = [
            {"tick": 20, "direction": -1},
            {"tick": 90, "direction": 1},
            {"tick": 180, "direction": -1},
        ]
        first = simulate_race(123456789, inputs, 5000)
        second = simulate_race(123456789, inputs, 5000)
        self.assertEqual(first, second)

    def test_races_longer_than_two_minutes_are_allowed(self):
        # 7,201 ticks is just over two minutes at 60 ticks/second.
        result = simulate_race(123, [], 7201)
        self.assertIn("score", result)
        self.assertIn("ticks", result)

    def test_two_hour_tick_limit_is_enforced(self):
        with self.assertRaises(ValueError):
            simulate_race(123, [], 432001)

    def test_different_seeds_produce_different_random_streams(self):
        first = XorShift32(123456789).random()
        second = XorShift32(987654321).random()
        self.assertNotEqual(first, second)

    def test_invalid_direction_is_rejected(self):
        with self.assertRaises(ValueError):
            simulate_race(123, [{"tick": 1, "direction": 0}], 10)

    def test_input_outside_race_is_rejected(self):
        with self.assertRaises(ValueError):
            simulate_race(123, [{"tick": 11, "direction": 1}], 10)


if __name__ == "__main__":
    unittest.main()
