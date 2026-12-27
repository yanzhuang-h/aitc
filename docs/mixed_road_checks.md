# 全登记口混合保护

在测试机无 .env 的隔离源码导出目录运行。两版必须用相同探针、配置、经验、种子及前序。旧版无本探针时仅在独立导出副本增加同一测试文件。结果写到各自新目录。

```bash
export TZ=Asia/Shanghai PYTHONHASHSEED=37
python -B -m test.test_mixed_roads > "$OUT/base.json"
# 切到候选导出目录后
python -B -m test.test_mixed_roads "$OUT/base.json" > "$OUT/candidate.json"
```

registry 按当前登记清单列出静态入口及开关。仅 1300271 学院桥有海淀样本依据，其他非通州口不推断行政区。batches 分开记录实际选择器、候选、校验摘要、回退、许可、入仓和受控端回送，order 保留全仓顺序。历史口没有平台许可时用 null。

复用固定输入、工作日 08:30 起的三轮以及 1700452 的合成时段切换。缺表暂停仅说明夹具没有对应资料。另用 test.integration.test_safety_gate 验证候选回退和复检。全部属于隔离验证，不能推断现场绿时、发送或效果。
