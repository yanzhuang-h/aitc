"""有序提问必须共用首问的查询范围，不将后问条件交给模型补猜。"""

import unittest

from agents.ops_routing import ORDERED
from test import test_ops_evidence_loop as loop


class OrderedScopeTests(unittest.TestCase):
    def setUp(self):
        self.http = loop.EvidenceLoopTests()
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def assert_clarified(self, text, **fields):
        with self.subTest(text=text):
            answer = self.http.ask([], text, **fields)
            self.assertEqual(self.http.steps[0]["mode"], "clarify")
            self.assertIn("请", answer["summary"])
            self.assertEqual(self.http.requests, [])
            self.assertEqual(self.http.calls, [])

    def test_later_locator_cannot_become_a_filter_on_first_request(self):
        self.assert_clarified(f"{loop.ROAD} 先查最新发了什么，再查2026-11-27 08:00配时依据")
        self.assert_clarified("先查实际发了什么，随后核实 1900001 的经验", date=loop.DAY, time="08:00")
        for later in (
            "查批次 B2 的配时依据", "看 B2 的绿波建议", "核对 batch ID=B2 的经验",
            "查 FLOW " + loop.OBS + " 是否计入", "核对复核任务编号 R-23 的报告",
            "查原因，接着看批次 B2 的绿波建议",
        ):
            self.assert_clarified(f"先查实际发了什么，再{later}", **loop.ROUND)

    def test_scope_switch_or_exclusion_never_uses_the_first_round(self):
        for later in (
            "然后核对 1900002 的配时依据", "最后查其他批次的绿波建议", "接下来核对另一个路口的依据",
            "接着看同一路口的下一轮", "再看不同路口的经验", "再换个时段查绿波", "再分析其他日期的原因",
            "再帮我查同口第二轮为什么这样发", "再看排除本批次后的经验", "之后查除这个路口外的建议", "最后看这个路口之外的建议",
            "再查前一天的经验是否影响绿时", "再查十分钟后的经验是否影响绿时", "再查下个时段的依据",
            "最后查2026年11月27日的发送原因", "再查08:01的原因", "再查同批依据，最后换个路口看绿波",
        ):
            self.assert_clarified(f"{loop.ROAD} {loop.DAY} 08:00 先查实际发了什么，{later}")

    def test_same_location_and_normalized_time_can_be_repeated(self):
        for link in ("接着", "再帮我", "最后"):
            with self.subTest(link=link):
                self.http.ask(
                    [{"tool_name": loop.SEND}, {"next": loop.WHY}, {"use_summary": True}],
                    f"{loop.ROAD} {loop.DAY} 08:00 批次 B1 先查实际发了什么，"
                    f"{link}查 {loop.ROAD} 2026年11月25日上午八点批次 B1 的配时依据",
                )
                self.assertEqual([c["tool"] for c in self.http.calls], [loop.SEND, loop.WHY])
                self.assertEqual(self.http.calls[1]["arguments"], dict(loop.ROUND, batch_id="B1"))

    def test_time_words_are_not_query_boundaries(self):
        self.assertIsNone(ORDERED.search("先查当天最后一分钟的过车情况"))
        self.assertIsNone(ORDERED.search("先核实最后一次实际发送"))
