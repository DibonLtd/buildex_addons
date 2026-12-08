from odoo.tests import BaseCase, tagged

from odoo.addons.oa_airtime.models.oa_msisdn import is_valid_msisdn, normalize_msisdn


@tagged("post_install", "-at_install", "oa_airtime")
class TestMsisdn(BaseCase):
    def test_every_way_of_writing_a_number_ends_up_the_same(self):
        for typed in ("0712345678", "712345678", "254712345678", "+254712345678", "+254 712-345 678",
                      "(0712) 345 678", "00254712345678", "0712.345.678"):
            with self.subTest(typed=typed):
                self.assertEqual(normalize_msisdn(typed), "254712345678")
        self.assertEqual(normalize_msisdn("0112345678"), "254112345678")

    def test_bad_numbers_are_caught(self):
        for typed in ("", "hello", "07123", "07123456789", "2547123456", "+254 7123 456 789"):
            with self.subTest(typed=typed):
                self.assertFalse(is_valid_msisdn(normalize_msisdn(typed)))
        self.assertTrue(is_valid_msisdn("447911123456"))  # another country stays as given
