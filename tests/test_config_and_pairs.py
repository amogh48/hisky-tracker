import tempfile
import unittest
from datetime import date
from pathlib import Path

from tracker.config import CONFIG_PATH, ConfigError, load_config
from tracker.pairs import count_nights

SETTINGS = """
[trip]
earliest_departure = 2027-03-29
latest_return = 2027-12-31
min_nights = 4
max_nights = 7
count_nights_from = "arrival"
[alerts]
# target_price = 550
failed_checks_before_alert = 3
"""


class CountingNights(unittest.TestCase):
    def test_night_on_the_plane(self):
        trip = date(2027, 3, 29), date(2027, 4, 5)  # also crosses a month end
        self.assertEqual(count_nights(*trip, "arrival"), 6)
        self.assertEqual(count_nights(*trip, "departure"), 7)


class LoadingConfig(unittest.TestCase):
    def load_with(self, old="", new=""):
        self.assertIn(old, SETTINGS)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text(SETTINGS.replace(old, new, 1), encoding="utf-8")
            return load_config(path)

    def test_the_real_file_loads(self):
        load_config(CONFIG_PATH)

    def test_target_price(self):
        self.assertIsNone(self.load_with().target_cents)
        config = self.load_with("# target_price = 550", "target_price = 549.99")
        self.assertEqual(config.target_cents, 54999)

    def test_mistakes_are_explained(self):
        for old, new, message in (
            ("earliest_departure = ", 'earliest_departure = "soon" #', "without quotes"),
            ("min_nights = ", "min_nights = 99 #", "larger than"),
            ("max_nights = ", "max_nights = 0 #", "1 or more"),
            ('count_nights_from = "', 'count_nights_from = "x', "must be"),
            ("[trip]", "[trips]", "section"),
            ("# target_price = 550", "target_price = 0", "price in euros"),
            ("# target_price = 550", 'target_price = "550"', "price in euros"),
            ("# target_price", "taget_price", "spelling"),
            ("[trip]", "[trip", "Can't read"),
        ):
            with self.subTest(new), self.assertRaisesRegex(ConfigError, message):
                self.load_with(old, new)


if __name__ == "__main__":
    unittest.main()
