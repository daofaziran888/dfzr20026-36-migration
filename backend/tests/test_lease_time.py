"""租约时间迁移与兼容办理的场景测试。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException, FastAPI
from fastapi.testclient import TestClient


from app.main import app
from app.store import store


class LeaseTimeMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.enterContext(self.temp)
        self.enterContext(patch.dict(os.environ, {
            "WORKBENCH_DB": str(Path(self.temp.name) / "workbench.sqlite3"),
            "DISPATCH_DB": str(Path(self.temp.name) / "dispatch.sqlite3"),
        }))
        # 单例存储的路径在构造时固定；每个用例重建一次，拿到干净的种子数据。
        store.__init__()
        self.client = TestClient(app)
        self.client.__enter__()
        self.enterContext(self.client)

    def _lease(self, task_id):
        response = self.client.get(f"/api/lease/by-task/{task_id}")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_migration_keeps_wall_time_and_resolves_zone(self):
        """有派发秒数的旧记录保留墙上时间，并记录按秒数核实的时区与到期秒数。"""
        row = self._lease("TASK-20251201-002")
        self.assertEqual(row["时间迁移状态"], "已迁移")
        self.assertEqual(row["领取时间"], "2025-12-01 14:00")
        self.assertEqual(row["到期时间"], "2025-12-01 15:00")
        self.assertEqual(row["派发秒数"], 1764568800)
        self.assertEqual(row["到期秒数"], 1764572400)
        self.assertEqual(row["时区"], "UTC+08:00")
        self.assertEqual(row["到期依据"]["类型"], "派发秒数")

    def test_missing_zone_is_not_guessed_from_server_time(self):
        """缺少依据的存量单显示尚缺的依据，且不能按服务器当前时区猜截止。"""
        row = self._lease("TASK-20251201-004")
        self.assertEqual(row["时间迁移状态"], "待补证")
        self.assertIsNone(row["effective_expiry_seconds"])
        self.assertTrue(row["尚缺依据"])
        response = self.client.post("/api/lease/ack", json={
            "任务编号": "TASK-20251201-004", "回执时间": "2025-12-01 15:10",
        })
        self.assertEqual(response.status_code, 409)
        self.assertIn("尚缺时区依据", response.json()["detail"]["error"])

    def test_dst_fold_is_reported_as_two_instants(self):
        """当地时间对应两个实际时点时给出候选，而不是擅自挑一个。"""
        from app.lease_time import derive, STATUS_EVIDENCE

        derivation = derive({
            "任务编号": "DST-01", "租约时长": "60min",
            "领取时间": "2025-11-02 01:30", "到期时间": "2025-11-02 02:30",
            "时区": "America/New_York",
        })
        self.assertEqual(derivation.status, STATUS_EVIDENCE)
        self.assertEqual(len(derivation.candidates), 2)

    def test_renewal_replay_after_lost_reply(self):
        """写成功但回包丢失：恢复时按原续约幂等，不再加 30 分钟。"""
        first = self.client.post("/api/lease/renew", json={
            "任务编号": "TASK-20251201-002",
            "from": "2025-12-01 15:00",
            "to": "2025-12-01 15:30",
            "提交时间": "2025-12-01 14:58",
        })
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertTrue(body["applied"])
        self.assertEqual(body["round"], 2)
        self.assertEqual(body["effective_expiry_seconds"], 1764574200)

        replay = self.client.post("/api/lease/renew", json={
            "任务编号": "TASK-20251201-002",
            "from": "2025-12-01 15:00",
            "to": "2025-12-01 15:30",
            "提交时间": "2025-12-01 14:58",
        }).json()
        self.assertTrue(replay["replayed"])
        self.assertFalse(replay["applied"])
        self.assertEqual(replay["round"], 2)
        self.assertEqual(replay["effective_expiry_seconds"], 1764574200)
        self.assertEqual(len(replay["renewals"]), 1)

    def test_receipt_uses_effective_extension(self):
        """15:10 的回执按已生效的延长办理。"""
        self.client.post("/api/lease/renew", json={
            "任务编号": "TASK-20251201-002",
            "from": "2025-12-01 15:00",
            "to": "2025-12-01 15:30",
        })
        receipt = self.client.post("/api/lease/ack", json={
            "任务编号": "TASK-20251201-002", "回执时间": "2025-12-01 15:10",
        })
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(receipt.json()["effective_round"], 2)
        self.assertEqual(receipt.json()["effective_expiry_seconds"], 1764574200)
        self.assertEqual(receipt.json()["basis"], "按已生效的延长办理")

    def test_same_wall_time_other_epoch_does_not_inherit_extension(self):
        """墙上时间相同、登记时区不同的租约不能继承这次授权。"""
        self.client.post("/api/lease/renew", json={
            "任务编号": "TASK-20251201-002",
            "from": "2025-12-01 15:00",
            "to": "2025-12-01 15:30",
        })
        row = self._lease("TASK-20251201-003")
        self.assertEqual(row["领取时间"], "2025-12-01 14:00")
        self.assertEqual(row["到期秒数"], 1764568800)
        self.assertEqual(row["时区"], "Asia/Tokyo")
        receipt = self.client.post("/api/lease/ack", json={
            "任务编号": "TASK-20251201-003", "回执时间": "2025-12-01 15:10",
        })
        self.assertEqual(receipt.status_code, 409)
        self.assertEqual(receipt.json()["detail"]["effective_expiry_seconds"], 1764568800)
        renewal = self.client.post("/api/lease/renew", json={
            "任务编号": "TASK-20251201-003",
            "from": "2025-12-01 15:00",
            "to": "2025-12-01 15:30",
            "时区": "UTC+08:00",
        })
        self.assertEqual(renewal.status_code, 409)

    def test_evidence_then_renew_known_round(self):
        """补证后旧显示与新秒数可核对到同一有效轮次。"""
        evidence = self.client.post("/api/lease/evidence", json={
            "任务编号": "TASK-20251201-004", "派发秒数": 1764568800,
        })
        self.assertEqual(evidence.status_code, 200)
        lease = evidence.json()["lease"]
        self.assertEqual(lease["effective_expiry_seconds"], 1764572400)
        self.assertEqual(lease["effective_expiry_readable"], "2025-12-01 15:00")

        renewal = self.client.post("/api/lease/renew", json={
            "任务编号": "TASK-20251201-004",
            "from": "2025-12-01 15:00",
            "to": "2025-12-01 15:30",
        })
        self.assertEqual(renewal.status_code, 200)
        self.assertEqual(renewal.json()["round"], 2)

        legacy = self.client.get("/api/lease/task/TASK-20251201-004").json()
        self.assertEqual(legacy["到期时间"], "2025-12-01 15:30")
        self.assertEqual(legacy["到期秒数"], renewal.json()["effective_expiry_seconds"])
        self.assertEqual(legacy["有效轮次"], renewal.json()["round"])

    def test_renew_rejects_foreign_base(self):
        """续约基准必须落在本租约已登记的有效轮次边界上。"""
        response = self.client.post("/api/lease/renew", json={
            "任务编号": "TASK-20251201-002",
            "from": "2025-12-01 14:00",
            "to": "2025-12-01 15:30",
        })
        self.assertEqual(response.status_code, 409)


if __name__ == "__main__":
    unittest.main()
