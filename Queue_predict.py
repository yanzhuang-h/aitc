from datetime import datetime, timedelta
import logging
import Lambdas
from datahub.prediction_repository import FilePredictionRepository, daily_samples
from datahub.prediction_windows import generate_target_windows, is_workday


logger = logging.getLogger(__name__)

# 所有需要处理的路口ID列表
INTERSECTION_IDS = Lambdas.intersection_list

def queue_pre_json_gen(intersection_queue_data, end_time):
    """生成排队数据JSON结构"""
    formatted_time = datetime.fromtimestamp(int(end_time) // 1000).strftime('%Y-%m-%d-%H:%M')
    return {
        'time': formatted_time,
        'queue_data': {
            # 历史预测器只接受七槽。实时排队保留扩展车道，写旧预测输入时只投影原七槽。
            iid: {direction: values[:7] for direction, values in data.items()}
            for iid, data in intersection_queue_data.items()
        }
    }

def read_queue_data(target_windows, repository):
    """读取窗口时间范围内的排队历史样本。"""
    return repository.read_history("queue_pre", target_windows)

def calculate_direction_averages(positions_list):
    
    assert len(positions_list) == 7, f"数据维度错误: 预期7个位置，实际为{len(positions_list)}"
    return [round(sum(col)/len(col), 2) if col else 0.0 
            for col in zip(*positions_list)]


def _append_queue(result, sample):
    # 旧算法对 7 个位置做 zip 后逐记录取平均。保留每条的顺序，不按位置跨记录求均值。
    for direction in result:
        values = sample.get(direction, ())
        result[direction].append(round(sum(values) / 7, 2) if len(values) == 7 else 0.0)


def process_intersection_queue(filtered_data, iid):
    result = {direction: [] for direction in "LRUD"}
    for entry in filtered_data:
        sample = entry.get("queue_data", {}).get(iid)
        if sample:
            _append_queue(result, sample)
    return result


def generate_time_windows(current_time=None):
    """生成当天预测时间窗口"""
    now = current_time or datetime.now()
    start = now.replace(hour=5, minute=0, second=0, microsecond=0)
    end = now.replace(hour=23, minute=50, second=0, microsecond=0)
    
    windows = []
    current = start
    while current <= end:
        windows.append((current, current + timedelta(minutes=10)))
        current += timedelta(minutes=10)
    
    # 处理23:50-23:59特殊窗口
    if windows[-1][0].minute == 50:
        windows[-1] = (windows[-1][0], windows[-1][0].replace(minute=59))
    
    return windows


def daily_queue_prediction(repository, current_time=None, *, intersection_ids=None):
    """以最终输出的大小为界，不缓存跨日原始排队记录。"""
    now = current_time or datetime.now()
    logger.info("开始生成排队预测文件")
    roads = tuple(INTERSECTION_IDS if intersection_ids is None else intersection_ids)
    predictions = {
        start.strftime("%Y-%m-%d-%H:%M"): {road: {d: [] for d in "LRUD"} for road in roads}
        for start, _ in generate_time_windows(now)
    }
    for key, record in daily_samples(repository, "queue_pre", predictions):
        bucket = predictions[key]
        for road, sample in record.get("queue_data", {}).items():
            if road in bucket and sample:
                _append_queue(bucket[road], sample)

    filepath = repository.save_daily_predictions("queue", now, predictions)
    logger.info("排队预测文件已生成: %s", filepath)

def get_current_queue_prediction(repository, current_time=None):
    """
    获取当前时间对应的排队预测数据
    参数：
        current_time: datetime对象，默认使用当前系统时间
    返回：
        预测数据字典 或 None（数据不存在时）
    """
    now = current_time or datetime.now()
    return repository.get_current_prediction("queue", now)


if __name__ == "__main__":
    # 测试时直接运行；正式运行由 PredictionScheduler 定时触发
    daily_queue_prediction(FilePredictionRepository())
    # 正式使用
    # setup_scheduler()
