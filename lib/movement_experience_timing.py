"""历史方向配时；保留离线回退来源，通过共用读取器刷新经验。"""

try:
    from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP
    from lib.data_ANS.experience_reader import load_experience_table, load_json_cached
    from lib.data_ANS.platform_phase_semantics import canonical_cross_config
except ModuleNotFoundError:
    from data_ANS.phase_definitions import PHASE_DIRECTION_MAP
    from data_ANS.experience_reader import load_experience_table, load_json_cached
    from data_ANS.platform_phase_semantics import canonical_cross_config

import json
import os
from app import config_store
from pathlib import Path

try:
    from lib.data_ANS.lane_policy import configured_movement_lane_policy
    from lib.instance_roads import road_group
except ModuleNotFoundError:  # Supports direct execution from the lib directory.
    from data_ANS.lane_policy import configured_movement_lane_policy
    from instance_roads import road_group

BASE_DIR = Path(__file__).resolve().parent  # lib 目录
info = config_store.config_path("lib/cross_info.json", BASE_DIR / "cross_info.json")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JIYAN_PATH = str(config_store.config_path("lib/offline_experience.json", os.path.join(BASE_DIR, "offline_experience.json")))
with open(info, 'r',encoding='utf-8') as f:
    lines3=json.load(f)

def jiangyan_biao_get(road_id):
    return load_experience_table(offline_path=JIYAN_PATH, road_id=road_id, include_online=False)[str(road_id)]


def quihe(L_set,L):
    sum=0
    for lan in L_set:
        sum+=L[lan]
    return sum


def _cross_config_for_road(road_id):
    # 平台配时路口读最新同步的 cross_info.json；历史路口沿用启动时快照。
    if road_group(road_id):
        return canonical_cross_config(str(road_id), load_json_cached(info).get(str(road_id), {}))
    return lines3.get(str(road_id), {})


def movement_lane_sets(road_id, direction, cross_config=None):
    if cross_config is None:
        cross_config = _cross_config_for_road(road_id)
    base_lanes = configured_movement_lane_policy(
        cross_config,
        direction,
    )["eligible"]
    left_turn_lanes = configured_movement_lane_policy(
        cross_config,
        direction + "TL",
    )["eligible"]
    return base_lanes, left_turn_lanes


def   chuli_shuju(road_id, flow_map_single_intersection, extend_map_single_intersection):
    # 每次计算使用同一配置快照，相位判断和车道需求不能各取一个版本。
    cross_config = _cross_config_for_road(road_id)
    liu={
        'U':[0]*10,
        'D': [0] * 10,
        'L': [0] * 10,
        'R': [0] * 10,
        'UTL': [0] * 10,
        'DTL': [0] * 10,
        'LTL': [0] * 10,
        'RTL': [0] * 10,
    }
    zhuangtai_set=set()

    for x in extend_map_single_intersection:
        zhuangtai_set.add(extend_map_single_intersection[x][0]['curStageNo'])




    for x in flow_map_single_intersection:
        for d in ['U','D','L','R']:
            for i in range(len(flow_map_single_intersection[x]['pass'][d])):
                liu[d][i]+= flow_map_single_intersection[x]['pass'][d][i]

    yingshe_1 = PHASE_DIRECTION_MAP
    print(liu)

    str={
        'U':0,
        'D':0,
        'L':0,
        'R':0,
        'UTL':0,
        'DTL':0,
        'LTL':0,
        'RTL':0,
    }
    print(zhuangtai_set,"uweweyudsnabksjd",road_id,"ksdjsakldjsakldsjadlksadjsalkdsajdslka")
    for x in zhuangtai_set:
        try:
            if x in cross_config['phase']:
                juti=yingshe_1[cross_config['phase'][x]]
                print(cross_config['phase'][x],juti,"wewebhjgsd")
                for d in juti:
                    print(d)
                    str[d]=1

        except:
            continue
    print(str,"kjsahdkjasdhkjashdksedsadasdsadj")

    jingyan_biao=jiangyan_biao_get(road_id)
    # print(jingyan_biao['U'],"nijdksdsdskdjsdkjsdkj")

    sch={
        'U':0,
        'D':0,
        'L':0,
        'R':0,
        'UTL':0,
        'DTL':0,
        'LTL':0,
        'RTL':0,
    }
    for d in jingyan_biao:

        if d in  ['UTL','DTL','LTL','RTL'] and str[d]!=0:
            dd = d[0]
            t = 0
            _, L_lan = movement_lane_sets(road_id, dd, cross_config)


            for time, key in jingyan_biao[d].items():

                # print(L_lan,liu[dd],quihe(L_lan,liu[dd]),"inytysdkjsahduwey")
                if int(quihe(L_lan,key) * 0.8) >= quihe(L_lan,liu[dd]):
                    sch[d] = int(time)+6
                    t = 1
                    break

                if t == 0:
                    k, v = next(reversed(jingyan_biao[dd].items()))
                    sch[d] = int(k)


        else:

            t = 0
            base_lanes, _ = movement_lane_sets(road_id, d, cross_config)
            for time, key in jingyan_biao[d].items():

                if int(quihe(base_lanes, key) * 0.8) >= quihe(base_lanes, liu[d]):
                    sch[d] = int(time)
                    t = 1
                    break
                if t == 0:
                    k, v = next(reversed(jingyan_biao[d].items()))
                    sch[d] = int(k)



    for d,zhi in str.items():
        if zhi==0:
            sch[d]=0



    print(liu,"sadsakldghueryuencvbjhfdghduyyuyryertji")
    sch1=[0]*10
    i=0
    for d,zhi in sch.items():
       sch1[i]=zhi
       i+=1
    print(sch,"oiuoiweyusdgsakjd",road_id,sch1)
    return sch1



def   chuli_shuju3(road_id, flow_map_single_intersection):
    cross_config = _cross_config_for_road(road_id)
    liu={
        'U':[0]*10,
        'D': [0] * 10,
        'L': [0] * 10,
        'R': [0] * 10,
        'UTL': [0] * 10,
        'DTL': [0] * 10,
        'LTL': [0] * 10,
        'RTL': [0] * 10,
    }







    for x in flow_map_single_intersection:
        for d in ['U','D','L','R']:
            for i in range(len(flow_map_single_intersection[x]['pass'][d])):
                liu[d][i]+= flow_map_single_intersection[x]['pass'][d][i]
    print(liu,"huybcbytyewilsafhkjshdlasiuwewe")
    yingshe_1 = {
        "UD": ["U", "D"],
        "LR": ["L", "R"],
        "RL": ["R", "L"],
        "DU": ["U", "D"],

        "UDL": ["UTL", "DTL"],
        "LRL": ["LTL", "RTL"],
        "DUL": ["UTL", "DTL"],

    }
    print(liu)

    str={
        'U':0,
        'D':0,
        'L':0,
        'R':0,
        'UTL':0,
        'DTL':0,
        'LTL':0,
        'RTL':0,
    }

    # # for x in zhuangtai_set:
    # #     try:
    # #         if x in lines3[road_id]['phase']:
    # #             juti=yingshe_1[lines3[road_id]['phase'][x]]
    # #             print(lines3[road_id]['phase'][x],juti,"wewebhjgsd")
    # #             for d in juti:
    # #                 print(d)
    # #                 str[d]=1
    # #
    # #     except:
    # #         continue
    #
    #
    jingyan_biao=jiangyan_biao_get(road_id)
    print(jingyan_biao['U'],"nijdksdsdskdjsdkjsjkdhksjdhskjdhsakjdhsakadsdkj")
    #
    sch={
        'U':0,
        'D':0,
        'L':0,
        'R':0,
        'UTL':0,
        'DTL':0,
        'LTL':0,
        'RTL':0,
    }

    for d in jingyan_biao:

        if d in  ['UTL','DTL','LTL','RTL']:
            dd = d[0]
            t = 0
            _, L_lan = movement_lane_sets(road_id, dd, cross_config)


            for time, key in jingyan_biao[d].items():


                if int(quihe(L_lan,key) * 0.8) >= quihe(L_lan,liu[dd]):
                    sch[d] = int(time)+6

                    t = 1
                    break
                if t == 0:
                    k, v = next(reversed(jingyan_biao[dd].items()))
                    sch[d] = int(k)
            print(d,sch[d], "inytysdkjsahduweysjduweyuwnsjdgsfbdmsl")
        else:
            t = 0
            base_lanes, _ = movement_lane_sets(road_id, d, cross_config)
            for time, key in jingyan_biao[d].items():

                if int(quihe(base_lanes, key) * 0.8) >= quihe(base_lanes, liu[d]):
                    sch[d] = int(time)
                    t = 1
                    break
                if t == 0:
                    k, v = next(reversed(jingyan_biao[d].items()))
                    sch[d] = int(k)
            print(d, sch[d], "inytysdkjsahduweysjduweyuwnsjdgsfbdmsl")


    # for d,zhi in str.items():
    #     if zhi==0:
    #         sch[d]=0




    sch1=[0]*10
    i=0
    for d,zhi in sch.items():
       sch1[i]=zhi
       i+=1
    print(sch1,"husdywuehskjdshdskjdshd")
    return sch1

