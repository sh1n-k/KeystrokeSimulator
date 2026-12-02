import unittest

from app.domain.validation import (
    cooldown_ms_from_seconds_text,
    cooldown_seconds_text,
    settings_number_entry_valid,
)


class TestCooldownSecondsText(unittest.TestCase):
    def test_seconds_text_to_ms(self):
        cases = {"": 0, "0": 0, "1": 1000, "1.": 1000, "1.5": 1500, "0.25": 250,
                 ".05": 50, "999.99": 999_990}
        for text, ms in cases.items():
            with self.subTest(text=text):
                self.assertEqual(cooldown_ms_from_seconds_text(text), ms)
        for bad in (".", "1.234", "1000", "-1", "1,5", "abc"):
            with self.subTest(bad=bad):
                self.assertIsNone(cooldown_ms_from_seconds_text(bad))

    def test_ms_to_seconds_text(self):
        cases = {0: "", 50: "0.05", 1000: "1", 1500: "1.5", 1250: "1.25"}
        for ms, text in cases.items():
            with self.subTest(ms=ms):
                self.assertEqual(cooldown_seconds_text(ms), text)


class TestValidateNumeric(unittest.TestCase):
    """settings_number_entry_valid: 설정 창 숫자 칸 검증"""

    def test_validate_numeric_basic(self):
        self.assertTrue(settings_number_entry_valid(""))
        self.assertTrue(settings_number_entry_valid("0"))
        self.assertTrue(settings_number_entry_valid("999"))

        self.assertFalse(settings_number_entry_valid("1000"))
        self.assertFalse(settings_number_entry_valid("01"))
        self.assertFalse(settings_number_entry_valid("abc"))
        self.assertFalse(settings_number_entry_valid("-5"))

    def test_validate_numeric_float(self):
        """부동소수점 입력은 거부"""
        self.assertFalse(settings_number_entry_valid("3.14"))

    def test_validate_numeric_very_large(self):
        """매우 큰 수는 거부 (>= 1000)"""
        self.assertFalse(settings_number_entry_valid("99999"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
