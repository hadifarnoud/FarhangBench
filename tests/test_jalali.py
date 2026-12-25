import unittest

from farhang.jalali import parse_gregorian, parse_jalali


class JalaliTest(unittest.TestCase):
    def test_parsing(self):
        self.assertEqual(parse_jalali("پاسخ: ۶ فروردین ۱۴۰۳"), (1403, 1, 6))
        self.assertEqual(parse_jalali("۱۴۰۳/۰۱/۰۶"), (1403, 1, 6))
        self.assertEqual(parse_gregorian("It was March 21, 2025."), (2025, 3, 21))
        self.assertEqual(parse_gregorian("21 March 2025"), (2025, 3, 21))
        self.assertEqual(parse_gregorian("۲۱ مارس ۲۰۲۵"), (2025, 3, 21))
        self.assertIsNone(parse_jalali("نمی‌دانم"))


if __name__ == "__main__":
    unittest.main()
