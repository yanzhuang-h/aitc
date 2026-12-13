"""按单路口统计发送日志，保留旧日志无法区分连接的事实。"""

from collections import defaultdict


class SendEvidence:
    """同一批次、同一帧，区分多订阅者和同连接跨广播重发。"""

    def __init__(self):
        self._by_connection = defaultdict(set)
        self._by_broadcast = defaultdict(set)
        self._connections = set()
        self._unknown = 0

    def observe(self, row, fingerprint):
        connection = row.get("AITC_CONNECTION_ID")
        broadcast = row.get("AITC_BROADCAST_ID")
        batch = row.get("AITC_DECISION_BATCH_ID")
        if not all(isinstance(v, str) and v.strip() for v in (connection, broadcast, batch, fingerprint)):
            self._unknown += 1
            return
        self._connections.add(connection)
        self._by_connection[batch, fingerprint, connection].add(broadcast)
        self._by_broadcast[batch, fingerprint, broadcast].add(connection)

    def summary(self):
        # 日志重复导入不算重发。没有可区分的记录时，不能结论为零次。
        return {
            "identified_connections": len(self._connections) or None,
            "unclassified_records": self._unknown,
            "multi_connection_broadcasts": (
                sum(len(ids) > 1 for ids in self._by_broadcast.values()) if self._connections else None
            ),
            "same_connection_rebroadcasts": (
                sum(len(ids) - 1 for ids in self._by_connection.values()) if self._connections else None
            ),
        }
