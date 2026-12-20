import collections
from datetime import datetime, timedelta
import json
import copy
import logging
import math
import time

from lib.data_ANS.lane_policy import LANE_COUNT, classify_lane_type
from lib.intersection_strategy import supports_online_experience_growth, uses_platform_phase_timing

logger = logging.getLogger("ProcessCacheData")


def process_flow_data(cache, lambdas_module, *, window_seconds=None, as_of=None, observed_lanes=None, evidence=None):
    """返回路口流量向量和按过车秒聚合的车道流量。"""
    vectors, flow_map, _ = aggregate_flow(
        cache, lambdas_module, window_seconds=window_seconds, as_of=as_of, observed_lanes=observed_lanes, evidence=evidence,
    )
    return vectors, flow_map


def _configured_extra_lane(layout, road, direction, index):
    """旧模板只含 0–6。平台扩展车道须在该进口登记，沿用经验向量的原始下标。"""
    if not uses_platform_phase_timing(road) or index >= LANE_COUNT:
        return False
    cross = getattr(layout, "platform_cross_info", {}).get(road)
    lanes = cross.get("LaneNo") if isinstance(cross, dict) else None
    approach = lanes.get(direction) if isinstance(lanes, dict) else None
    return isinstance(approach, dict) and classify_lane_type(approach.get(str(index)))["control"] != "unverified"


def aggregate_flow(cache, lambdas_module, *, window_seconds=None, as_of=None, observed_lanes=None, evidence=None):
    """聚合车道流量并返回处理计数。指定窗长时，在线路口按 FLOW.ts 取左开右闭区间。"""
    flow_map = copy.deepcopy(lambdas_module.map_lambda)
    if window_seconds is not None:
        end_ms = int((time.time() if as_of is None else as_of) * 1000)
        start_ms = end_ms - window_seconds * 1000
    location_to_intersection = lambdas_module.location_to_intersection_lambda
    # 重置流量统计 顺序LRUD
    intersection_flow = copy.deepcopy(lambdas_module.intersection_flow_lambda)

    if evidence is not None:
        evidence.update(cutoff_ms=end_ms if window_seconds is not None else None,
                        window_seconds=window_seconds, roads={})
    counters = collections.Counter()
    accepted_by_road = collections.Counter()
    outside_by_road = collections.Counter()
    for flow_data in cache:
        counters["input_records"] += 1
        try:
            ddbh = int(flow_data["jtll_ddbh"])
            raw_lane = flow_data.get("ycsb_cdbh")
            try:
                cdbh = int(raw_lane) if type(raw_lane) in (str, int) else -1
            except ValueError:
                cdbh = -1
            if cdbh < 0:
                counters["invalid_lane"] += 1
                continue
            passage_ms = int(flow_data["ts"])
            mapping = location_to_intersection.get(ddbh)
            if mapping is None:
                counters["unmapped_detector"] += 1
                continue
            intersection_id, direction = mapping
            if intersection_id in lambdas_module.aibi_to_xinkongji:
                intersection_id = lambdas_module.aibi_to_xinkongji[intersection_id]
            if intersection_id not in flow_map:
                counters["unregistered_intersection"] += 1
                continue
            template = lambdas_module.flow_map_single_intersection_lambda
            lanes = template["pass"].get(direction)
            if direction not in ("L", "R", "U", "D") or lanes is None:
                counters["invalid_direction"] += 1
                continue
            if cdbh >= len(lanes) and not _configured_extra_lane(lambdas_module, intersection_id, direction, cdbh):
                counters["invalid_lane"] += 1
                continue
            if (window_seconds is not None and not start_ms < passage_ms <= end_ms
                    and supports_online_experience_growth(intersection_id)):
                counters["outside_event_window"] += 1
                outside_by_road[intersection_id] += 1
                continue
            start_time_second = str(passage_ms // 1000)
            if start_time_second not in flow_map[intersection_id]:
                flow_map[intersection_id][start_time_second] = copy.deepcopy(template)
            bucket = flow_map[intersection_id][start_time_second]
            vector = bucket["pass"][direction]
            if cdbh >= len(vector):
                vector.extend([0] * (LANE_COUNT - len(vector)))
            vector[cdbh] += 1
            bucket["count"][direction] += 1
            intersection_flow[intersection_id][("L", "R", "U", "D").index(direction)] += 1
            if observed_lanes is not None and intersection_id in observed_lanes:
                last = observed_lanes[intersection_id]
                key = (str(ddbh), direction, cdbh)
                last[key] = max(last.get(key, 0), passage_ms / 1000)
            if evidence is not None:
                group = evidence["roads"].setdefault(
                    intersection_id, {"ids": [], "unidentified": 0, "accepted": 0}
                )
                group["accepted"] += 1
                identifier = flow_data.get("AITC_FLOW_ID")
                if isinstance(identifier, str) and len(identifier) == 32 and len(group["ids"]) < 4096:
                    group["ids"].append(identifier)
                else:
                    group["unidentified"] += 1
            counters["accepted"] += 1
            accepted_by_road[intersection_id] += 1
        except (KeyError, TypeError, ValueError, OverflowError):
            # 单条异常记录不能中断其余缓存的统计，避免后续路口被统计为假零流量。
            counters["malformed_record"] += 1
            continue
    summary = {"counts": dict(counters), "accepted_by_road": dict(accepted_by_road)}
    if window_seconds is not None:
        summary["window_seconds"] = window_seconds
    if outside_by_road:
        summary["outside_event_window_by_road"] = dict(outside_by_road)
    logger.info("flow_aggregation %s", json.dumps(summary, separators=(",", ":")))
    return intersection_flow, flow_map, counters


def valid_queue_value(value):
    return (type(value) is int or (type(value) is float and math.isfinite(value))) and value >= 0


def _record_reported_queue(bucket, direction, lane, row):
    """保留实报车道，模板零值和缺少的布尔标志都不能证明下游畅通。"""
    reports = bucket.setdefault("lane_reports", {})
    length = row["queue"]
    flag = row.get("downstream_blocked")
    # Conflicting or absent reports cannot confirm clearance. Keep a veto
    # from any explicit blockage and both ends of the measured queue range.
    low = high = length
    blocked, clear = flag is True, flag is False
    lanes = reports.setdefault(direction, {})
    key = str(lane)
    if key in lanes:
        previous_low, previous_high, was_blocked, was_clear = lanes[key]
        low, high = min(low, previous_low), max(high, previous_high)
        blocked, clear = blocked or was_blocked, clear and was_clear
    lanes[key] = (low, high, blocked, clear)


def process_queue_data(cache, lambdas_module):
    lengths, buckets, _ = aggregate_queue(cache, lambdas_module)
    return lengths, buckets


def aggregate_queue(cache, lambdas_module):
    """与 FLOW 共用进口和车道口径。逐路口返回异常字段，保留其余车道的有效实报。"""
    logger.info("Processing queue data...")
    queue_map = copy.deepcopy(lambdas_module.map_lambda)
    max_queue_lengths = copy.deepcopy(lambdas_module.max_lengths_lambda)
    invalid_fields = collections.defaultdict(set)
    location_to_intersection = lambdas_module.location_to_intersection_lambda
    valid_data_count = 0
    # 遍历所有的排队数据
    for data in cache:
        try:
            
            # 确保数据是一个字典，如果是字符串，则先解析为字典
            if isinstance(data, str):
                item_data = json.loads(data)
            elif isinstance(data, dict):
                item_data = data
            else:
                continue
            
            # 解析排队数据
            ddbh = int(item_data.get("jtll_ddbh"))
            start_time_second=str(int(item_data.get("start_time"))//1000)
            if ddbh not in location_to_intersection:
                continue  # 跳过未知方向的数据
            valid_data_count+=1
            intersection_id,direction=location_to_intersection.get(ddbh)
            if lambdas_module.aibi_to_xinkongji.__contains__(intersection_id):
                intersection_id=lambdas_module.aibi_to_xinkongji.get(intersection_id)
            platform_timing = uses_platform_phase_timing(intersection_id)
            car_nums = item_data.get("car_nums")
            if not isinstance(car_nums, list):
                invalid_fields[intersection_id].add("queue.car_nums")
                continue

            for row in car_nums:
                if not isinstance(row, dict):
                    invalid_fields[intersection_id].add("queue.car_nums")
                    continue
                raw_lane = row.get("ycsb_cdbh")
                if type(raw_lane) not in (str, int):
                    # 旧路口的数值转换保留，视频诊断仍须指明车道格式错误。
                    invalid_fields[intersection_id].add("queue.car_nums.ycsb_cdbh")
                    if platform_timing:
                        continue
                try:
                    lane = int(raw_lane)
                except (ValueError, TypeError, OverflowError):
                    invalid_fields[intersection_id].add("queue.car_nums.ycsb_cdbh")
                    continue
                template = lambdas_module.queue_map_single_intersection_lambda
                width = len(template["queue"][direction])
                if lane < 0 or (lane >= width and not _configured_extra_lane(
                        lambdas_module, intersection_id, direction, lane)):
                    invalid_fields[intersection_id].add("queue.car_nums.ycsb_cdbh")
                    continue
                length, total = row.get("queue"), row.get("all")
                # 先校验再建桶，坏记录不能生成零排队或下游畅通证据。
                if platform_timing:
                    bad_length, bad_total = not valid_queue_value(length), not valid_queue_value(total)
                    if bad_length:
                        invalid_fields[intersection_id].add("queue.car_nums.queue")
                    if bad_total:
                        invalid_fields[intersection_id].add("queue.car_nums.all")
                    if bad_length or bad_total:
                        continue
                elif not isinstance(length, (int, float)) or not isinstance(total, (int, float)):
                    continue
                if start_time_second not in queue_map[intersection_id]:
                    queue_map[intersection_id][start_time_second] = copy.deepcopy(template)
                bucket = queue_map[intersection_id][start_time_second]
                maxima = max_queue_lengths[intersection_id][direction]
                lengths, totals = bucket["queue"][direction], bucket["all"][direction]
                for vector in (maxima, lengths, totals):
                    if lane >= len(vector):
                        vector.extend([0] * (LANE_COUNT - len(vector)))
                maxima[lane] = max(maxima[lane], length)
                lengths[lane], totals[lane] = length, total
                if platform_timing:
                    _record_reported_queue(bucket, direction, lane, row)

        except json.JSONDecodeError:
            continue  # 如果 JSON 解析出错，跳过该条数据
        except KeyError as e:
            logger.error(f"Error processing queue data: Missing expected key {e}")
        except Exception as e:
            logger.error(f"Error processing queue data: {e}")
    logger.info("Queue data processed: %s valid records", valid_data_count)
    return max_queue_lengths, queue_map, dict(invalid_fields)


def process_stage_data(cache, lambdas_module):
    """仅统计已进入 STAGE 缓存的记录，坏记录不能截断同批后续数据。"""
    stage_map = copy.deepcopy(lambdas_module.map_lambda)
    counters = collections.Counter()
    malformed_by_road = collections.Counter()
    for stage_data in cache:
        counters["input_records"] += 1
        if not isinstance(stage_data, dict):
            counters["malformed_record"] += 1
            continue
        intersection_id = stage_data.get("CrossId")
        if not isinstance(intersection_id, str) or not intersection_id.strip():
            counters["malformed_record"] += 1
            continue
        try:
            intersection_id = lambdas_module.aibi_to_xinkongji.get(intersection_id, intersection_id)
            if intersection_id not in stage_map:
                counters["unregistered_intersection"] += 1
                continue
            start_time_second = int(stage_data.get("time")) // 1000
            stage_no = int(stage_data.get("curStageNo"))
            stage_length = int(stage_data.get("curStageLen"))
        except (TypeError, ValueError, OverflowError):
            counters["malformed_record"] += 1
            # 仅记录已知路口，既便于定位源头，也不回显整条报文。
            if isinstance(intersection_id, str) and intersection_id in stage_map:
                malformed_by_road[intersection_id] += 1
            continue
        bucket = stage_map[intersection_id].setdefault(
            start_time_second, copy.deepcopy(lambdas_module.stage_map_lambda))
        bucket["curStageNo"] = stage_no
        bucket["curStageLen"] = stage_length
        counters["accepted"] += 1
    log = logger.warning if counters["malformed_record"] else logger.info
    log("stage_aggregation %s", json.dumps({
        "counts": dict(counters), "malformed_by_road": dict(malformed_by_road),
    }, separators=(",", ":")))
    return stage_map

def process_extend_data(cache, lambdas_module):
    logger.info("Processing extend data...")
    extend_map = copy.deepcopy(lambdas_module.map_lambda)
    try:
        for extend_data in cache:
            if len(extend_data) != 2 or not isinstance(extend_data[1], dict):
                logger.warning("Skipped invalid extend data type: %s", type(extend_data))
                continue
            intersection_id = extend_data[1].get('CrossId')
            if lambdas_module.aibi_to_xinkongji.__contains__(intersection_id):
                intersection_id = lambdas_module.aibi_to_xinkongji.get(intersection_id)
            if not extend_map.__contains__(intersection_id):
                continue
            start_time_sec = extend_data[0]
            extend_map[intersection_id].setdefault(start_time_sec, []).append(extend_data[1])
    except KeyError as e:
        logger.error(f"Missing key in extend data: {e}")
    except Exception as e:
        logger.error(f"Error processing extend data: {e}")
    logger.debug("Extend data processed: %s", extend_map)
    return extend_map

def process_online_data(cache, lambdas_module):
    online_map = copy.deepcopy(lambdas_module.online_data_map_lambda)

    for online_data in cache:
        if len(online_data) != 2 or not isinstance(online_data[1], dict):
            logger.warning("Skipped invalid online data type: %s", type(online_data))
            continue
        
        
        raw_time,data_dict = online_data
        rid=data_dict.get('rid')
        
        if None in (rid, raw_time):
            logger.warning("Missing required fields in online data: %s", online_data)
            continue
        
        start_time_sec = raw_time
        if start_time_sec is None:
            logger.warning("Invalid online timestamp: %s", raw_time)
            continue

        if rid not in online_map:
            logger.warning("Unregistered online rid: %s", rid)
            continue

        online_map[rid].setdefault(start_time_sec, []).append(data_dict)
    return online_map



def process_latest_data(cache, lambdas_module):
    latest_map = copy.deepcopy(lambdas_module.latest_data_map_lambda)
    
    for latest_data in cache:

        if len(latest_data) != 2 or not isinstance(latest_data[1], dict):
            logger.warning("Invalid latest data structure: %s", latest_data)
            continue
        

        raw_time, data_dict = latest_data
        inter_id = data_dict.get('inter_id')
        start_time_sec = raw_time

        if None in (inter_id, start_time_sec):
            logger.warning("Missing required fields in latest data: %s", latest_data)
            continue

        if inter_id not in latest_map:
            logger.warning("Unregistered latest inter_id: %s", inter_id)
            continue

        latest_map[inter_id].setdefault(start_time_sec, []).append(data_dict)
    
    return latest_map

def process_radar_data(cache, lambdas_module):
    """
    处理除事件数据以外的雷达数据，更新雷达事件map。
    """
    radarMap = copy.deepcopy(lambdas_module.map_lambda)
    
    for cache_data in cache:
        if len(cache_data) != 2 or not isinstance(cache_data[1], dict):
            logger.warning(f"process radar data:Invalid radar data structure: {cache_data}")
            continue
        ts, radar_data = cache_data
        deviceNo = radar_data.get("deviceNo")
        if deviceNo is None:
            logger.warning("process radar data:Missing deviceNo in radar data.")
            continue
        if deviceNo not in lambdas_module.device_to_location:
            logger.warning(f"process radar data:Device {deviceNo} not registered in device_to_location.")
            continue
        intersection_id, direction=lambdas_module.device_to_location[deviceNo]
        if lambdas_module.aibi_to_xinkongji.__contains__(intersection_id):
            intersection_id = lambdas_module.aibi_to_xinkongji.get(intersection_id)
        radarMap[intersection_id].setdefault(int(ts),[]).append(radar_data)
    # logger.info(f"Processed radar data: {radarMap}")
    return radarMap

def process_radar_event_data(eventmap, overflowWariningMap, lambdas_module):
    overflowMap= copy.deepcopy(lambdas_module.map_lambda)
    for event_type,map in eventmap.items():
        if event_type not in lambdas_module.radar_event_list:
            logger.warning(f"process radar event data:Unknown event type {event_type}.")
            continue
        elif event_type == "OverFlow":
            overflowMap = process_overflow_events(map, overflowWariningMap, lambdas_module)
    return overflowMap
            

def process_overflow_events(overflowEventMap, overflowWariningMap, lambdas_module):
    overflowMap = copy.deepcopy(lambdas_module.map_lambda)
    
    for devNo, overflow_data in overflowEventMap.items():
        if devNo not in lambdas_module.device_to_location:
            logger.warning(f"process overflow event: Device {devNo} not registered in device_to_location.")
            continue
        intersection_id, direction=lambdas_module.device_to_location[devNo]
        overflowMap.setdefault(intersection_id, {}).setdefault(f"overflow_{direction}", lambdas_module.eventMap_Overflow_lambda)
        if overflowWariningMap[intersection_id].get(direction) is not None:
            overflowMap[intersection_id][f"overflow_{direction}"]['distance'] = overflowWariningMap[intersection_id][direction].get("distance")
        createtime = overflow_data.get("createTime")
        
        # 安全处理createTime
        if not createtime or str(createtime).strip() == '':
            logger.warning(f"process overflow event: Missing or empty createTime for device {devNo}. Setting state to '0'.")
            # 当createTime为空时，认为是过期事件，设置state为'0'
            overflowMap[intersection_id][f"overflow_{direction}"]["state"] = '0'
            overflowMap[intersection_id][f"overflow_{direction}"]["createTime"] = ""
            continue
        
        try:
            past_time = datetime.strptime(str(createtime), '%Y-%m-%d %H:%M:%S')
            now = datetime.now()
            
            if (now - past_time) > timedelta(minutes=10):
                overflowMap[intersection_id][f"overflow_{direction}"]["state"] = '0'
            else:
                overflowMap[intersection_id][f"overflow_{direction}"]["state"] = '1'
                
            overflowMap[intersection_id][f"overflow_{direction}"]["createTime"] = str(createtime)
            
        except ValueError as e:
            logger.error(f"process overflow event: Invalid createTime format '{createtime}' for device {devNo}: {e}. Setting state to '0'.")
            overflowMap[intersection_id][f"overflow_{direction}"]["state"] = '0'
            overflowMap[intersection_id][f"overflow_{direction}"]["createTime"] = str(createtime) if createtime else ""
            
        except Exception as e:
            logger.error(f"process overflow event: Unexpected error processing device {devNo}: {e}. Setting state to '0'.")
            overflowMap[intersection_id][f"overflow_{direction}"]["state"] = '0'
            overflowMap[intersection_id][f"overflow_{direction}"]["createTime"] = str(createtime) if createtime else ""
    logger.info(f"Processed overflow events: {overflowMap}")
    
    for intersection_id,directionMap in overflowWariningMap.items():
        if directionMap is None:
            continue
        for direction,warningData in directionMap.items():
            if warningData is None:
                continue
            if overflowMap[intersection_id].get(f"overflow_{direction}") is None:
                overflowMap[intersection_id][f"overflow_{direction}"] = lambdas_module.eventMap_Overflow_lambda.copy()
            overflowMap[intersection_id][f"overflow_{direction}"]['distance'] = warningData.get("distance")
            ts=warningData.get("ts")
            if ts is not None:
                overflowMap[intersection_id][f"overflow_{direction}"]['createTime'] = str(int(ts)//1000)
    logger.info(f"Final overflow map after merging warnings: {overflowMap}")
    return overflowMap       

def process_boyan_data(cache, lambdas_module):
    boyan_map = copy.deepcopy(lambdas_module.map_lambda)
    for data in cache:
        if len(data) != 2 or not isinstance(data[1], dict):
            logger.warning(f"process boyan data:Invalid boyan data structure: {data}")
            continue
        ts, boyan_data = data
        deviceId = boyan_data.get("deviceId")
        if deviceId is None:
            logger.warning("process boyan data:Missing deviceId in boyan data.")
            continue
        if deviceId not in lambdas_module.boyan_device_to_location:
            logger.warning(f"process boyan data:Device {deviceId} not registered in boyan_device_to_location.")
            continue
        intersection_id, direction=lambdas_module.boyan_device_to_location[deviceId]
        if lambdas_module.aibi_to_xinkongji.__contains__(intersection_id):
            intersection_id = lambdas_module.aibi_to_xinkongji.get(intersection_id)
        boyan_map[intersection_id].setdefault(direction, {})
        boyan_map[intersection_id][direction].setdefault(int(ts),[]).append(boyan_data)
    return boyan_map
