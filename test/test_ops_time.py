import unittest

from agents.ops_time import normalize_time


class OpsTimeTest(unittest.TestCase):
    def test_dates_and_minute_precision(self):
        for text in (
            "2026 年 11 月 25 日早八点",
            "2026年11月25号上午 8 点整",
            "二〇二六年十一月二十五日早上八点",
            "２０２６／１１／２５ ８：００",
            "2026.11.25 8:00",
            "2026-11-25 08:00",
        ):
            with self.subTest(text=text):
                self.assertEqual(normalize_time(text), "2026-11-25 08:00")
        self.assertEqual(normalize_time("2024/2/9"), "2024-02-09")

    def test_clock_and_road_are_distinct(self):
        for text, clock in (
            ("早上八点零分零二秒", "08:00:02"),
            ("早上 8 点 0 分 14 秒", "08:00:14"),
            ("08：00：00", "08:00:00"),
            ("八时五十六分零秒", "08:56:00"),
            ("凌晨十二点半", "00:30"),
            ("中午十二点", "12:00"),
            ("下午三点", "15:00"),
            ("下午3:07", "15:07"),
            ("晚上八点半", "20:30"),
        ):
            with self.subTest(text=text):
                self.assertEqual(normalize_time(text + "1900001路口"), f"{clock} 1900001路口")
        self.assertEqual(normalize_time("1900001早八点"), "1900001 08:00")
        self.assertEqual(normalize_time("8点半20秒发了什么"), "08:30:20 发了什么")
        self.assertEqual(normalize_time("八点十五实际发了什么"), "08:15 实际发了什么")
        self.assertEqual(normalize_time("上午八点十五那轮"), "08:15 那轮")
        self.assertEqual(normalize_time("早八点一共过了几辆车"), "08:00 一共过了几辆车")

    def test_keep_all_candidates_and_boundaries(self):
        self.assertEqual(normalize_time("早上 8 点整到 8 点 01 分这一分钟"), "08:00 到 08:01 这一分钟")
        self.assertEqual(normalize_time("八点零分两秒还是08:00:52"), "08:00:02 还是 08:00:52")
        self.assertEqual(normalize_time("2026/2/1 和 2026.2.2"), "2026-02-01 和 2026-02-02")

    def test_no_clock_from_ids_durations_or_unknown_periods(self):
        for text in (
            "1900001号路口早高峰，上午还是下午",
            "11月25号早上那轮",
            "第一阶段 30 秒，2 号方案，批次 B1",
            "批次 B-2026-11-25-08，FLOW 2026-11-25_flow.txt#L1234567",
            "批次号 1234567，按交班本来，就查 52 秒那轮",
            "第八点，方案B1时长不对",
            "批次号：2026-2-1，方案2时，麻烦详细一点",
        ):
            with self.subTest(text=text):
                self.assertEqual(normalize_time(text), text)

    def test_invalid_time_never_becomes_a_valid_lookup(self):
        for text in ("2026/2/29", "2026年13月1号", "上午15点", "8点 30 秒", "24:00", "8点60分", "08:00:60"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                normalize_time(text)
