"""只在本地业务装配时应用安装身份，离线比对使用报告与静态基准。"""
from app.paths import PLATFORM_ONLY
from lib.road_groups import TONGZHOU as BEIJING_TONGZHOU

TONGZHOU = frozenset() if PLATFORM_ONLY else BEIJING_TONGZHOU


def road_group(road_id):
    return "tongzhou" if str(road_id) in TONGZHOU else None
