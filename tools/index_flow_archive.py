"""兼容原有按日构建 FLOW 索引的命令。"""

from tools.index_traffic_archive import main as index_archives


def main(argv=None):
    return index_archives(argv, flow_only=True)


if __name__ == "__main__":
    raise SystemExit(main())
