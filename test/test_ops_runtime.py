"""复用 LangChain 编排，工具处理器和业务证据始终来自当前调用。"""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
import unittest
from unittest.mock import patch

from agents.ops_agent import OpsAgent, SEND, LEARNING
from agents.ops_routing import QueryTurn
from app.core.tool_registry import ToolRegistry
from models import ModelGateway
from models.schemas import ModelResponse
from tools.eval_ops_agent import ScriptedProvider


class InvestigationRuntimeTests(unittest.TestCase):
    def agent(self, owner, provider, barrier=None):
        tools = ToolRegistry()

        def sent(cross_id, **kwargs):
            if barrier:
                barrier.wait(timeout=8)
            batch = f"{owner}-{cross_id}"
            return dict(status="ok", summary="发送记录 " + batch + "。", data=dict(
                status="sent", sent=[dict(batch_id=batch)], files_checked={"send":{"state":"matched"}}))

        def learned(cross_id, batch_id, **kwargs):
            return dict(status="ok", summary="已复核 " + owner + "。", data=dict(
                status="partial", cross_id=cross_id, decision_batch_id=batch_id))

        tools.register(SEND, "查询发送", {}, sent)
        tools.register(LEARNING, "同批经验", {}, learned)
        tools.register("green_wave.delete", "不可调用", {}, self.fail)
        return OpsAgent(ModelGateway(provider), registry=tools, planning=False)

    def ask(self, agent, road):
        turn = QueryTurn()
        result = agent.run({"request_text": f"{road} 2026-11-25 08:00 先查实际发了什么，再查同批经验是否影响绿时"},
                           turn=turn)
        return result, turn

    def test_reusable_program_has_no_per_request_state(self):
        from agents.ops_runtime import evidence_agent
        from langchain_core.caches import InMemoryCache
        from langchain_core.globals import get_llm_cache, set_llm_cache

        class Provider(ScriptedProvider):
            def invoke(self, request):
                payload = json.loads(request.messages[-1].content)
                action = {"next": LEARNING} if "可续查" in payload else {"tool_name": SEND}
                return ModelResponse(content=json.dumps(action))

        evidence_agent.cache_clear()
        self.addCleanup(evidence_agent.cache_clear)
        self.addCleanup(set_llm_cache, get_llm_cache())
        set_llm_cache(InMemoryCache())
        # 预热。新宿主使用相同工具签名，但处理器和模型完全不同。
        self.ask(self.agent("warm", Provider([], "warm")), "1700035")
        barrier = Barrier(4)
        agents = [self.agent(label, Provider([], label), barrier) for label in ("a", "b")]
        ids, queries = set(), set()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.ask, agents[i % 2], str(1700035 + i)) for i in range(4)]
            for i, future in enumerate(futures):
                result, turn = future.result(timeout=15)
                owner = "ab"[i % 2]
                batch = f"{owner}-{1700035+i}"
                trace = result["meta"]["trace"]
                queries.add(trace["query_trace_id"])
                self.assertEqual(turn.arguments["batch_id"], batch)
                self.assertEqual(result["data"]["decision_batch_id"], batch)
                self.assertEqual(result["summary"], f"发送记录 {batch}。已复核 {owner}。")
                self.assertEqual(trace["model_usage"]["calls"], 2)
                calls = [s for s in trace["steps"] if s["name"] == "tool"]
                self.assertEqual([s["tool"] for s in calls], [SEND, LEARNING])
                ids.update(s["tool_call_id"] for s in calls)
                self.assertTrue(all(s["model"] == owner for s in trace["steps"] if s["name"].startswith("model.")))
        self.assertEqual(len(queries), 4)
        self.assertEqual(len(ids), 8)
        self.assertEqual(evidence_agent.cache_info().misses, 1)
        self.assertEqual(evidence_agent.cache_info().hits, 4)

    def test_duplicate_action_fields_are_not_last_writer_wins(self):
        provider = ScriptedProvider([], "fixture")
        agent = self.agent("a", provider)
        first = ModelResponse(content='{"tool_name":"green_wave.delete","tool_name":"query_round_send"}')
        with patch.object(provider, "invoke", return_value=first):
            result, turn = self.ask(agent, "1700035")
            self.assertIsNone(turn.tool)
            self.assertEqual(result["data"]["status"], "clarify")
        with patch.object(provider, "invoke", side_effect=[
            ModelResponse(content='{"tool_name":"query_round_send"}'),
            ModelResponse(content='{"next":"green_wave.delete","next":"query_learning_evidence"}'),
        ]):
            result, turn = self.ask(agent, "1700035")
            self.assertEqual(turn.tool, SEND)
            self.assertEqual(result["data"]["status"], "sent")
            self.assertEqual(result["meta"]["stop_reason"], "use_tool_result")
