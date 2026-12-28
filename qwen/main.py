"""保留本地 0.6B 冒烟的模块和脚本入口。"""
if __name__ == "__main__":
    from pathlib import Path
    import runpy

    # 直接在旧目录启动时，仓库根未必在 sys.path。
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "model/qwen/main.py"), run_name="__main__")
else:
    import sys
    from model.qwen import main as _implementation

    sys.modules[__name__] = _implementation
