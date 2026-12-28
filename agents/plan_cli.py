"""兼容独立 Agent 公开命令。源码与编译包装都转交实际的同一份 main。"""
from agent.plan_cli import OpsMemory, PlanBackend, PlanService, _LoopbackClient, local_gateway, main


if __name__ == "__main__":
    main()
