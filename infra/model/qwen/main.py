"""保留旧目录的脚本和导入，直至本地冒烟调用者迁到 qwen.main。"""
if __name__ == "__main__":
    from pathlib import Path
    import runpy

    # 旧的 cd infra/model/qwen && python main.py 不依赖仓库根在 sys.path 中。
    runpy.run_path(str(Path(__file__).resolve().parents[3] / "qwen/main.py"), run_name="__main__")
else:
    import sys
    from qwen import main as _implementation

    sys.modules[__name__] = _implementation
