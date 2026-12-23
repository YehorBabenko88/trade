import unittest
from decimal import Decimal as D

from market_math import volume_profile_value_area


class ValueAreaTests(unittest.TestCase):
    def test_area_grows_toward_heavier_neighbour_until_share(self):
        profile = {D("99"): D("10"), D("100"): D("30"), D("101"): D("40"),
                   D("102"): D("15"), D("103"): D("5")}
        r = volume_profile_value_area(profile)
        self.assertEqual(r["poc"], D("101"))
        # 40 -> +30 (100) = 70 of 100 total reaches 70 %.
        self.assertEqual((r["val"], r["vah"]), (D("100"), D("101")))
        self.assertEqual(r["volume"], D("100"))
        self.assertEqual(r["area_volume"], D("70"))
        self.assertEqual(r["levels"], 5)

    def test_equal_neighbours_extend_upward_and_poc_ties_take_lowest_price(self):
        profile = {D("1"): D("5"), D("2"): D("9"), D("3"): D("9"), D("4"): D("5")}
        r = volume_profile_value_area(profile, share=D("0.5"))
        self.assertEqual(r["poc"], D("2"))
        self.assertEqual((r["val"], r["vah"]), (D("2"), D("3")))

    def test_full_share_covers_every_level(self):
        profile = {D("1"): D("1"), D("5"): D("3"), D("9"): D("1")}
        r = volume_profile_value_area(profile, share=D("1"))
        self.assertEqual((r["val"], r["vah"], r["area_volume"]), (D("1"), D("9"), D("5")))

    def test_empty_and_zero_profiles_have_no_area(self):
        self.assertIsNone(volume_profile_value_area({}))
        self.assertIsNone(volume_profile_value_area({D("1"): D("0")}))

    def test_invalid_input_is_refused(self):
        for share in (D("0"), D("1.1"), 0.7, D("NaN")):
            with self.assertRaises(ValueError):
                volume_profile_value_area({D("1"): D("1")}, share=share)
        with self.assertRaises(ValueError):
            volume_profile_value_area({D("1"): D("-1")})
        with self.assertRaises(ValueError):
            volume_profile_value_area({1.0: D("1")})


if __name__ == "__main__":
    unittest.main()
