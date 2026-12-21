import json
import os
import tempfile


def unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON key")
    return data


def read_json_object(path, *, object_pairs_hook=None, required=False):
    # exists() 也会在无权限或软链接断开时返回 False，不能据此新建空表。
    try:
        os.lstat(path)
    except FileNotFoundError:
        if required:
            raise
        return {}

    with open(path, "r", encoding="utf-8-sig") as file:
        data = json.load(file, object_pairs_hook=object_pairs_hook)

    if not isinstance(data, dict):
        raise ValueError(f"{os.path.basename(path)} must contain a JSON object")
    return data


def write_json_object(path, data):
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target_dir,
            delete=False,
        ) as temp_file:
            temp_path = temp_file.name
            json.dump(data, temp_file, ensure_ascii=False, indent=4)
            temp_file.write("\n")
            temp_file.flush()
            os.fsync(temp_file.fileno())
            os.chmod(temp_file.name, 0o644)

        os.replace(temp_path, path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
