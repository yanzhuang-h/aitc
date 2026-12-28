"""仅验证 0.6B 工具入口。子进程不加载第三方包、权重或外部服务。"""
from contextlib import nullcontext
from importlib import import_module
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch


def _probe(root, mode):
    legacy = root / "infra/model/qwen/main.py"
    weights = legacy.with_name("Qwen3-0.6B")
    old, new = "infra.model.qwen.main", "qwen.main"
    thinking = mode in ("old_module", "new_first")
    sys.argv = ["main.py", "--prompt", "probe", "--max-new-tokens", "3"]
    if thinking:
        sys.argv.append("--thinking")

    # 仅子进程内注入，-I -S 隔离用户路径及 site-packages。
    sys.modules["numpy"] = SimpleNamespace(__version__="1.26.4")
    sys.modules["torch"] = SimpleNamespace(__version__="2.4.1", inference_mode=nullcontext)
    api = sys.modules["transformers"] = MagicMock()
    tokenizer = api.AutoTokenizer.from_pretrained.return_value
    class Inputs(dict):
        input_ids = SimpleNamespace(shape=(1, 2))

    tokenizer.return_value.to.return_value = Inputs()
    tokenizer.decode.side_effect = ("", "probe")
    model = api.AutoModelForCausalLM.from_pretrained.return_value
    model.generate.return_value.__getitem__.return_value.__getitem__.return_value.tolist.return_value = [7]
    exists = Path.exists
    with patch.object(Path, "exists", lambda path: path == weights or exists(path)):
        # 发布包原本只编译该辅助脚本，包内测试走编译模块，源码另验证直接调用和 -m。
        if mode == "old_script" and legacy.is_file():
            sys.path.insert(0, str(legacy.parent))
            runpy.run_path(str(legacy), run_name="__main__")
        else:
            sys.path.insert(0, str(root))
            if mode.endswith("_module") and legacy.is_file():
                runpy.run_module(old if mode == "old_module" else new, run_name="__main__")
            else:
                first, second = (new, old) if mode.startswith("new") else (old, new)
                module = import_module(first)
                assert module is import_module(second)
                assert module.MODEL_PATH == weights
                module.main()

    api.AutoTokenizer.from_pretrained.assert_called_once_with(weights, local_files_only=True)
    api.AutoModelForCausalLM.from_pretrained.assert_called_once_with(
        weights, torch_dtype="auto", device_map="auto", local_files_only=True,
    )
    template = tokenizer.apply_chat_template.call_args
    assert template.args[0][-1] == {"role": "user", "content": "probe"}
    assert template.kwargs["enable_thinking"] is thinking
    model.generate.assert_called_once_with(max_new_tokens=3, do_sample=True, top_k=20,
                                           temperature=0.6 if thinking else 0.7,
                                           top_p=0.95 if thinking else 0.8)


class QwenSmokeTests(TestCase):
    def test_local_only_entries_and_import_orders(self):
        here = Path(__file__).resolve()
        with TemporaryDirectory() as tmp:
            for mode in ("old_script", "old_module", "new_module", "old_first", "new_first"):
                with self.subTest(guard=mode):
                    proc = subprocess.run(
                        [sys.executable, "-I", "-S", "-B", str(here), str(here.parents[1]), mode],
                        cwd=tmp, env={"HOME": tmp}, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stdout.strip(), "content:\nprobe")

    def test_only_compile_smoke_sources(self):
        from tools import release

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ("infra/model/qwen", "qwen", "model/qwen"):
                for name in ("main.py", "Qwen3-0.6B/weights.bin", ".cache/asset", "params.safetensors"):
                    path = root / folder / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
            for name in ("qwen/__init__.py", "model/__init__.py", "model/qwen/__init__.py",
                         "model/payload.py", "model/.env", "model/tokenizer.json"):
                (root / name).touch()
            release.prune(root)
            self.assertEqual({p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()},
                             {"qwen/__init__.py", "infra/model/qwen/main.py", "qwen/main.py",
                              "model/__init__.py", "model/qwen/__init__.py", "model/qwen/main.py"})
            modules, _ = release.collect_modules(root)
            self.assertCountEqual(modules, [("model.qwen.main", "model/qwen/main.py"),
                                            ("infra.model.qwen.main", "infra/model/qwen/main.py"),
                                            ("qwen.main", "qwen/main.py")])


if __name__ == "__main__":
    _probe(Path(sys.argv[1]), sys.argv[2])
