from datetime import datetime, timedelta
import logging
import Lambdas
from datahub.prediction_repository import FilePredictionRepository, daily_samples
from datahub.prediction_windows import generate_target_windows, is_workday


logger = logging.getLogger(__name__)


def flow_pre_json_gen(intersection_flow_duration1, intersection_flow_duration2, end_time):
    formatted_time = datetime.fromtimestamp(int(end_time) // 1000).strftime('%Y-%m-%d-%H:%M')
    flow_pre_data = {
        'time': formatted_time,
        'flow_data': {}
    }
    # 两个窗口来自本轮同一注册快照。撤销和新登记后不能再索引启动名单。
    if intersection_flow_duration1.keys() != intersection_flow_duration2.keys():
        raise ValueError("FLOW prediction window road sets differ")
    for intersection_id in intersection_flow_duration1:
        flow_data = {
            'flow_dur1': intersection_flow_duration1[intersection_id],
            'flow_dur2': intersection_flow_duration2[intersection_id]
        }
        flow_pre_data['flow_data'][intersection_id] = flow_data
    return flow_pre_data

def read_filtered_data_by_window(target_windows, repository):
    """读取窗口时间范围内的历史样本（适配特殊窗口）。"""
    return repository.read_history("flow_pre", target_windows)

def calculate_positional_averages(durations_list):
    """计算各位置平均值"""
    averages = []
    for positions in durations_list:
        avg = sum(positions) / len(positions) if positions else 0.0
        averages.append(round(avg, 2))
    return averages


class _FlowAverage:
    """只保留八个位置的和及该口有效记录数，按原记录顺序累计。"""

    __slots__ = ("count", "first", "second")

    def __init__(self):
        self.count = 0
        self.first = [0] * 4
        self.second = [0] * 4

    def add(self, sample):
        self.count += 1
        for name, totals in (("flow_dur1", self.first), ("flow_dur2", self.second)):
            values = sample.get(name, ())
            if len(values) == 4:
                for i in range(4):
                    totals[i] += values[i]

    def result(self):
        return tuple([round(total / self.count, 2) if self.count else 0.0 for total in totals]
                     for totals in (self.first, self.second))


def calculate_intersection_data(filtered_data, intersection_id):
    average = _FlowAverage()
    for record in filtered_data:
        sample = record.get("flow_data", {}).get(intersection_id)
        if sample:
            average.add(sample)
    return average.result()


def generate_time_windows(start_time_str, end_time_str, current_time=None):
    """生成当天的所有时间窗口（含23:50特殊处理）"""
    now = current_time or datetime.now()
    try:
        start_time = datetime.strptime(f"{now:%Y-%m-%d}-{start_time_str}", "%Y-%m-%d-%H:%M")
        end_time = datetime.strptime(f"{now:%Y-%m-%d}-{end_time_str}", "%Y-%m-%d-%H:%M")
    except ValueError:
        raise ValueError("时间格式应为HH:MM（24小时制）")

    windows = []
    current = start_time
    
    # 生成常规十分钟窗口
    while current <= end_time - timedelta(minutes=10):
        window_end = current + timedelta(minutes=10)
        windows.append((current, window_end))
        current = window_end
    
    # 处理23:50特殊窗口
    if end_time.strftime("%H:%M") == "23:50":
        special_window_start = end_time
        special_window_end = end_time.replace(hour=23, minute=59)
        windows.append((special_window_start, special_window_end))
    
    return windows

def get_intersection_pre_map_for_window(target_window, repository):
    """获取指定时间窗口的预测数据"""
    window_start, window_end = target_window
    target_time_str = window_start.strftime("%Y-%m-%d-%H:%M")
    
    # 判断日期类型
    is_workday_mode = is_workday(window_start)
    required_days = 10 if is_workday_mode else 3
    
    # 生成历史时间窗口
    historical_windows = generate_target_windows(target_time_str, required_days, is_workday_mode)
    
    # 读取并过滤数据
    filtered_data = read_filtered_data_by_window(historical_windows, repository)
    
    # 计算所有路口数据
    flow_pre_map = {}
    for intersection_id in Lambdas.intersection_list:
        avg_dur1, avg_dur2 = calculate_intersection_data(filtered_data, intersection_id)
        flow_pre_map[intersection_id] = {
            'avg_dur1': avg_dur1,
            'avg_dur2': avg_dur2
        }
    
    return {
        "timestamp": window_start.strftime("%Y-%m-%d-%H:%M"),
        "data": flow_pre_map
    }


def daily_prediction_job(repository, current_time=None, *, intersection_ids=None):
    """每日预测只扫描每个同型日一次，空窗仍输出全部注册路口的零值。"""
    now = current_time or datetime.now()
    logger.info("开始生成流量预测文件")
    roads = tuple(Lambdas.intersection_list if intersection_ids is None else intersection_ids)
    registered = set(roads)
    windows = generate_time_windows("05:00", "23:50", now)
    averages = {start.strftime("%Y-%m-%d-%H:%M"): {} for start, _ in windows}
    for key, record in daily_samples(repository, "flow_pre", averages):
        bucket = averages[key]
        for road, sample in record.get("flow_data", {}).items():
            if road in registered and sample:
                if road not in bucket:
                    bucket[road] = _FlowAverage()
                bucket[road].add(sample)

    daily_predictions = {}
    empty = _FlowAverage()
    for key in list(averages):
        bucket = averages.pop(key)
        result = daily_predictions[key] = {}
        for road in roads:
            first, second = bucket.get(road, empty).result()
            result[road] = {"avg_dur1": first, "avg_dur2": second}

    filepath = repository.save_daily_predictions("flow", now, daily_predictions)
    logger.info("流量预测文件已生成: %s", filepath)

def get_current_flow_prediction(repository, current_time=None):
    """
    获取当前时间对应的流量预测数据
    参数：
        current_time: datetime对象，默认使用当前系统时间
    返回：
        预测数据字典 或 None（数据不存在时）
    """
    now = current_time or datetime.now()
    return repository.get_current_prediction("flow", now)
if __name__ == "__main__":
    # 首次启动时立即执行一次（测试用；正式运行由 PredictionScheduler 定时触发）
    daily_prediction_job(FilePredictionRepository())
    
    # 正式运行使用定时任务
    # setup_scheduler()
