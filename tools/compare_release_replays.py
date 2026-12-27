"""保留日包比较、旧脚本和 -m 调用，直至这些调用方全部迁移。"""
import sys

if __name__ == "__main__":
    if __package__:
        from evaluation.core.compare_release_replays import main
    else:
        # 直接调用时只为导入临时提供工程根，保持调用者相对路径和工作目录。
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        try:
            from evaluation.core.compare_release_replays import main
        finally:
            sys.path.pop(0)
    raise SystemExit(main())

from evaluation.core import compare_release_replays as _implementation

sys.modules[__name__] = _implementation
