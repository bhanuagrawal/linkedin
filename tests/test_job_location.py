import unittest

from parsers import jd_v3
from pipeline_headless import _drop_unknown_city


class JobLocationTest(unittest.TestCase):
    def test_reads_location_from_meta_line(self):
        for line, want in (("Gurugram, Haryana, India \u00b7 2 days ago \u00b7 Over 100", "Gurugram, Haryana, India"),
                           ("India \u00b7 Reposted 3 weeks ago", "India")):
            raw = {"title": "Android Engineer | PayPay India | LinkedIn",
                   "body": f"PayPay India\n\nAndroid Engineer\n\n{line}\n", "desc": "x"}
            self.assertEqual(jd_v3.parse(raw)["location"], want)

    def test_drops_invented_city_only_when_location_unknown(self):
        for city in ("Tokyo", ""):
            note = f"Hi A, the Android Engineer role at PayPay India in {city}, bringing Kotlin."
            self.assertEqual(_drop_unknown_city(note, "PayPay India", ""),
                             "Hi A, the Android Engineer role at PayPay India, bringing Kotlin.")
            self.assertEqual(_drop_unknown_city(note, "PayPay India", "Gurugram"), note)


if __name__ == "__main__":
    unittest.main()
