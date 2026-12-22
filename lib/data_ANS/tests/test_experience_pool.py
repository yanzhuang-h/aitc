import json
import tempfile
import unittest
from pathlib import Path

from lib.data_ANS.experience_pool import (
    ExperiencePool,
    blend_eligible_lane_updates,
    blend_experience_tables,
    densest_cluster_median,
    nearest_rank_percentile,
    select_pool_lane_value,
    select_audit_gated_table,
    run_daily_pool_update,
)


def _candidate(date, value, window_start):
    return {
        "roads": {
            "1300069": {
                "directions": {
                    "U": {
                        "60": [
                            {
                                "date": date,
                                "window_start": window_start,
                                "flow": [0, value, value + 1, 0, 0, 0, 0, 0, 0, 0],
                                "metadata": {"valid_cycle_count": 3},
                            }
                        ]
                    }
                }
            }
        }
    }


class ExperiencePoolTests(unittest.TestCase):
    def test_nearest_rank_eightieth_percentile(self):
        self.assertEqual(nearest_rank_percentile(range(1, 11), 0.8), 8)
        self.assertEqual(
            nearest_rank_percentile([1, 1, 1, 1, 5, 6, 7, 8, 9, 10], 0.8),
            8,
        )

    def test_densest_cluster_median_flattens_low_and_high_groups(self):
        values = (
            [8, 9, 10]
            + [48, 49, 50, 50, 50, 51] * 3
            + [90, 95, 100, 105, 110, 115, 120, 125, 130]
        )

        selected, report = densest_cluster_median(values)

        self.assertEqual(len(values), 30)
        self.assertEqual(selected, 50)
        self.assertEqual(report["cluster_size"], 15)
        self.assertEqual(report["cluster_lower"], 48)
        self.assertEqual(report["cluster_upper"], 50)
        self.assertEqual(report["cluster_width"], 2)
        self.assertEqual(report["outside_cluster_count"], 15)

        _, selection_report = select_pool_lane_value(values)
        self.assertEqual(selection_report["selected_value"], 50)
        self.assertEqual(selection_report["p80_reference_value"], 100)

    def test_densest_cluster_tie_prefers_higher_capacity_group(self):
        selected, report = densest_cluster_median([10] * 15 + [20] * 15)

        self.assertEqual(selected, 20)
        self.assertEqual(report["cluster_lower"], 20)
        self.assertEqual(report["cluster_upper"], 20)

    def test_pool_selector_can_still_use_p80_for_comparison(self):
        selected, report = select_pool_lane_value(
            list(range(1, 11)),
            selection_method="p80",
        )

        self.assertEqual(selected, 8)
        self.assertEqual(report["selection_method"], "p80")

    def test_lane_pool_and_compression(self):
        pool = ExperiencePool()
        samples = _candidate("d1", 1, 100)
        samples["roads"]["1300069"]["directions"]["U"]["60"].extend(
            _candidate("d1", 2, 200)["roads"]["1300069"]["directions"]["U"]["60"]
        )
        samples["roads"]["1300069"]["directions"]["U"]["60"].extend(
            _candidate("d1", 9, 300)["roads"]["1300069"]["directions"]["U"]["60"]
        )
        stats = pool.add_candidate_samples(samples)
        self.assertEqual(stats["accepted_samples"], 3)
        full = pool.build_full_pool()
        self.assertEqual(
            len(full["roads"]["1300069"]["U"]["60"]["1"]),
            3,
        )
        table, report = pool.compress(percentile=0.8)
        self.assertEqual(table["1300069"]["U"]["60"][1], 9)
        self.assertEqual(table["1300069"]["U"]["60"][2], 10)
        self.assertEqual(
            report["roads"]["1300069"]["summary"]["candidate_samples"],
            3,
        )

        duplicate_stats = pool.add_candidate_samples(samples)
        self.assertEqual(duplicate_stats["accepted_samples"], 0)
        self.assertEqual(duplicate_stats["duplicate_samples"], 3)

    def test_capacity_lane_mask_does_not_add_zero_records_for_other_lanes(self):
        pool = ExperiencePool()
        sample = _candidate("d1", 12, 100)
        sample["roads"]["1300069"]["directions"]["U"]["60"][0][
            "flow"
        ] = [99, 12] + [0] * 8
        sample["roads"]["1300069"]["directions"]["U"]["60"][0][
            "metadata"
        ]["capacity_lane_indexes"] = [1]

        stats = pool.add_candidate_samples(sample)

        self.assertEqual(stats["accepted_samples"], 1)
        self.assertEqual(stats["lane_records_added"], 1)
        self.assertEqual(stats["masked_lane_records"], 9)
        lane_map = pool.build_full_pool()["roads"]["1300069"]["U"]["60"]
        self.assertNotIn("0", lane_map)
        self.assertEqual(lane_map["1"][0]["flow"], 12)

    def test_blend_preserves_missing_points(self):
        old = {
            "1300069": {
                "U": {"60": [10, 20, 0, 0, 0, 0, 0, 0, 0, 0]},
                "D": {"40": [3, 0, 0, 0, 0, 0, 0, 0, 0, 0]},
            }
        }
        new = {
            "1300069": {
                "U": {
                    "60": [20, 10, 0, 0, 0, 0, 0, 0, 0, 0],
                    "70": [8, 0, 0, 0, 0, 0, 0, 0, 0, 0],
                }
            }
        }
        result, report = blend_experience_tables(old, new)
        self.assertEqual(result["1300069"]["U"]["60"][:2], [12, 18])
        self.assertEqual(result["1300069"]["U"]["70"][0], 8)
        self.assertEqual(result["1300069"]["D"]["40"][0], 3)
        self.assertEqual(report["points_blended"], 1)
        self.assertEqual(report["new_points_added"], 1)
        self.assertEqual(report["old_points_preserved"], 1)

    def test_audit_gated_selection_uses_p80_and_skips_low_support(self):
        samples = {
            "roads": {
                "1300069": {
                    "directions": {
                        "U": {
                            "60": [
                                {
                                    "date": "d1" if value < 12 else "d2",
                                    "window_start": value,
                                    "flow": [value] + [0] * 9,
                                }
                                for value in (10, 10, 11, 12, 50)
                            ],
                            "61": [
                                {
                                    "date": "d1",
                                    "window_start": 1,
                                    "flow": [10] + [0] * 9,
                                },
                                {
                                    "date": "d2",
                                    "window_start": 2,
                                    "flow": [11] + [0] * 9,
                                },
                            ],
                        }
                    }
                }
            }
        }
        audit = {
            "roads": {
                "1300069": {
                    "directions": {
                        "U": {
                            "60": {
                                "sample_count": 5,
                                "dates": ["d1", "d2"],
                                "flags": [
                                    "isolated_dominant_max",
                                    "iqr_high_outlier",
                                ],
                            },
                            "61": {
                                "sample_count": 2,
                                "dates": ["d1", "d2"],
                                "flags": ["low_support"],
                            },
                        }
                    }
                }
            }
        }

        table, report = select_audit_gated_table(samples, audit)

        self.assertEqual(table["1300069"]["U"]["60"][0], 12)
        self.assertNotIn("61", table["1300069"]["U"])
        point = report["roads"]["1300069"]["directions"]["U"]["60"]
        self.assertEqual(
            point["decision"],
            "accepted_p80_replacing_isolated_outlier",
        )
        self.assertEqual(report["summary"]["rejected_insufficient_samples"], 1)

    def test_audit_gated_selection_ignores_unselected_lane_zeros(self):
        samples = {
            "roads": {
                "1300069": {
                    "directions": {
                        "U": {
                            "60": [
                                {
                                    "date": "d1" if value < 12 else "d2",
                                    "window_start": value,
                                    "flow": [99, value] + [0] * 8,
                                    "metadata": {
                                        "capacity_lane_indexes": [1]
                                    },
                                }
                                for value in (10, 10, 11, 12, 50)
                            ]
                        }
                    }
                }
            }
        }
        audit = {
            "roads": {
                "1300069": {
                    "directions": {
                        "U": {
                            "60": {
                                "sample_count": 5,
                                "dates": ["d1", "d2"],
                                "flags": [],
                            }
                        }
                    }
                }
            }
        }

        table, _ = select_audit_gated_table(samples, audit)

        self.assertEqual(table["1300069"]["U"]["60"], [0, 12] + [0] * 8)

    def test_daily_updates_are_chronological_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate_path = root / "candidate.json"
            full_pool_path = root / "full_pool.json"
            old_path = root / "old.json"
            output_path = root / "table.json"
            candidate = _candidate("d1", 10, 100)
            candidate["roads"]["1300069"]["directions"]["U"]["60"].append(
                _candidate("d2", 20, 200)["roads"]["1300069"]["directions"]["U"]["60"][0]
            )
            candidate_path.write_text(json.dumps(candidate), encoding="utf-8")
            old_path.write_text(
                json.dumps({
                    "1300069": {
                        "U": {"60": [0] * 10}
                    }
                }),
                encoding="utf-8",
            )

            result, report = run_daily_pool_update(
                str(candidate_path),
                str(full_pool_path),
                str(old_path),
                str(output_path),
                min_sample_count=1,
            )
            self.assertEqual(result["1300069"]["U"]["60"][1], 6)
            self.assertEqual(
                report["days"]["d1"]["status"],
                "pool_updated_table_updated",
            )
            self.assertEqual(
                report["days"]["d2"]["status"],
                "pool_updated_table_updated",
            )

            output_path.unlink()
            rerun_result, rerun_report = run_daily_pool_update(
                str(candidate_path),
                str(full_pool_path),
                str(old_path),
                str(output_path),
                min_sample_count=1,
            )
            self.assertEqual(rerun_result, result)
            self.assertTrue(output_path.exists())
            self.assertIn("#state.rolling_table", rerun_report["effective_old_table_path"])
            self.assertEqual(rerun_report["days"]["d1"]["status"], "already_applied")
            self.assertEqual(rerun_report["days"]["d2"]["status"], "already_applied")

    def test_same_day_can_add_new_roads_without_reblending_existing_roads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate_path, pool_path = root/"candidate.json", root/"pool.json"
            old_path, output_path = root/"old.json", root/"output.json"
            old_path.write_text("{}")
            first = _candidate("d1", 10, 100)
            candidate_path.write_text(json.dumps(first))
            args = tuple(str(p) for p in (candidate_path, pool_path, old_path, output_path))
            first_table, _ = run_daily_pool_update(*args, min_sample_count=1)
            # 同时覆盖仅有整日标记的旧经验池迁移。
            pool = json.loads(pool_path.read_text())
            del pool["state"]["daily_runs"]["d1"]["processed_road_ids"]
            pool_path.write_text(json.dumps(pool))
            more = _candidate("d1", 30, 100)
            first["roads"]["1300086"] = more["roads"]["1300069"]
            candidate_path.write_text(json.dumps(first))
            updated, report = run_daily_pool_update(*args, min_sample_count=1)
            self.assertEqual(updated["1300069"], first_table["1300069"])
            self.assertIn("1300086", updated)
            self.assertEqual(report["days"]["d1"]["processed_road_ids"], ["1300069", "1300086"])
            pool_before = json.loads(pool_path.read_text())
            rerun, report = run_daily_pool_update(*args, min_sample_count=1)
            self.assertEqual(rerun, updated)
            self.assertEqual(report["days"]["d1"]["status"], "already_applied")
            self.assertEqual(json.loads(pool_path.read_text())["roads"], pool_before["roads"])

    def test_retry_recovers_committed_pool_when_output_write_crashes(self):
        from unittest.mock import patch
        import lib.data_ANS.experience_pool as module
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate, pool, old, output = [root/name for name in ("candidate.json","pool.json","old.json","output.json")]
            candidate.write_text(json.dumps(_candidate("d1", 10, 100)))
            old.write_text("{}")
            original = module._write_json_atomic
            def fail_output(path, data):
                if str(path) == str(output):
                    raise OSError("simulated interruption after pool commit")
                return original(path, data)
            args = tuple(str(p) for p in (candidate,pool,old,output))
            with patch.object(module,"_write_json_atomic",side_effect=fail_output):
                with self.assertRaises(OSError):
                    run_daily_pool_update(*args,min_sample_count=1,authoritative_old_table=True)
            saved = json.loads(pool.read_text())["state"]["rolling_table"]
            recovered, report = run_daily_pool_update(*args,min_sample_count=1,authoritative_old_table=True)
            self.assertEqual(recovered,saved)
            self.assertEqual(json.loads(output.read_text()),saved)
            self.assertTrue(report["publication_recovery_required"])

    def test_late_same_road_date_fails_without_modifying_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate,pool,old,output = [root/name for name in ("candidate.json","pool.json","old.json","output.json")]
            old.write_text("{}")
            args = tuple(str(p) for p in (candidate,pool,old,output))
            candidate.write_text(json.dumps(_candidate("d2", 20, 200)))
            run_daily_pool_update(*args,min_sample_count=1)
            before = (pool.read_bytes(),output.read_bytes())
            candidate.write_text(json.dumps(_candidate("d1", 10, 100)))
            with self.assertRaisesRegex(ValueError,"chronological rebuild"):
                run_daily_pool_update(*args,min_sample_count=1)
            self.assertEqual((pool.read_bytes(),output.read_bytes()),before)

    def test_concurrent_road_updates_preserve_both_roads(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pool,old,output = root/"pool.json", root/"old.json", root/"output.json"
            old.write_text("{}")
            first,second = root/"a.json", root/"b.json"
            first.write_text(json.dumps(_candidate("d1", 10, 100)))
            data = _candidate("d1", 20, 100)
            data["roads"]["1300086"] = data["roads"].pop("1300069")
            second.write_text(json.dumps(data))
            barrier = threading.Barrier(2)
            def update(candidate):
                barrier.wait(timeout=5)
                return run_daily_pool_update(str(candidate),str(pool),str(old),str(output),min_sample_count=1)
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(update,p) for p in (first,second)]
                for future in futures:future.result(timeout=10)
            self.assertEqual(set(json.loads(pool.read_text())["roads"]),{"1300069","1300086"})
            self.assertEqual(set(json.loads(output.read_text())),{"1300069","1300086"})

    def test_processes_updating_same_pool_preserve_both_roads(self):
        import multiprocessing
        context = multiprocessing.get_context("fork")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pool,old,output = root/"pool.json",root/"old.json",root/"output.json"
            old.write_text("{}")
            candidates = []
            for index,road in enumerate(("1300069","1300086")):
                data = _candidate("d1", 10+index, 100)
                data["roads"] = {road:data["roads"]["1300069"]}
                path=root/f"{index}.json";path.write_text(json.dumps(data));candidates.append(path)
            gate = context.Event()
            def update(candidate):
                gate.wait(5)
                run_daily_pool_update(str(candidate),str(pool),str(old),str(output),min_sample_count=1)
            processes = [context.Process(target=update,args=(p,)) for p in candidates]
            for process in processes:process.start()
            gate.set()
            for process in processes:
                process.join(10)
                if process.is_alive():process.terminate();process.join()
                self.assertEqual(process.exitcode,0)
            self.assertEqual(set(json.loads(output.read_text())),{"1300069","1300086"})

    def test_acknowledged_publication_does_not_undo_deliberate_rollback(self):
        from lib.data_ANS.experience_pool import acknowledge_pool_publication
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            candidate,pool,old,output=[root/name for name in ("candidate.json","pool.json","old.json","output.json")]
            old.write_text("{}")
            candidate.write_text(json.dumps(_candidate("d1",10,100)))
            args=tuple(str(p) for p in (candidate,pool,old,output))
            table,_=run_daily_pool_update(*args,min_sample_count=1,authoritative_old_table=True)
            acknowledge_pool_publication(str(pool),table)
            # 运行表已成功发布过；主动回滚到空基表后不应自动恢复被撤回的版本。
            rolled_back,report=run_daily_pool_update(*args,min_sample_count=1,authoritative_old_table=True)
            self.assertEqual(rolled_back,{})
            self.assertFalse(report["publication_recovery_required"])

    def test_collection_only_road_is_stored_but_cannot_change_table(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate_path = root / "candidate.json"
            full_pool_path = root / "full_pool.json"
            old_path = root / "old.json"
            output_path = root / "table.json"
            candidate = _candidate("2026-07-24", 20, 100)
            candidate["roads"]["1300086"] = {
                "directions": {
                    "U": {
                        "60": _candidate(
                            "2026-07-24",
                            50,
                            100,
                        )["roads"]["1300069"]["directions"]["U"]["60"]
                    }
                }
            }
            old_table = {
                road_id: {"U": {"60": [0, 10, 11] + [0] * 7}}
                for road_id in ("1300069", "1300086")
            }
            candidate_path.write_text(json.dumps(candidate), encoding="utf-8")
            old_path.write_text(json.dumps(old_table), encoding="utf-8")

            result, report = run_daily_pool_update(
                str(candidate_path),
                str(full_pool_path),
                str(old_path),
                str(output_path),
                min_sample_count=1,
                update_road_ids={"1300069"},
            )

            self.assertNotEqual(result["1300069"], old_table["1300069"])
            self.assertEqual(result["1300086"], old_table["1300086"])
            pool = json.loads(full_pool_path.read_text(encoding="utf-8"))
            self.assertIn("1300069", pool["roads"])
            self.assertIn("1300086", pool["roads"])
            day_report = report["days"]["2026-07-24"]
            self.assertGreater(day_report["update_withheld_lane_cells"], 0)
            self.assertEqual(report["update_road_ids"], ["1300069"])

    def test_cumulative_threshold_updates_only_eligible_lane(self):
        pool = ExperiencePool()
        samples = {
            "roads": {
                "1": {
                    "directions": {
                        "U": {
                            "60": [
                                {
                                    "date": "2026-07-24",
                                    "window_start": index * 600,
                                    "source_id": f"sample-{index}",
                                    "flow": [0, 40 + index, 80 + index] + [0] * 7,
                                    "metadata": {
                                        "capacity_lane_indexes": (
                                            [1, 2] if index < 29 else [1]
                                        )
                                    },
                                }
                                for index in range(30)
                            ]
                        }
                    }
                }
            }
        }
        pool.add_candidate_samples(samples)
        table2, masks, report = pool.compress_eligible_lane_updates(
            {
                ("1", "U", "60", 1),
                ("1", "U", "60", 2),
            },
            min_sample_count=30,
        )

        self.assertEqual(masks["1"]["U"]["60"], [1])
        self.assertGreater(table2["1"]["U"]["60"][1], 0)
        self.assertEqual(report["summary"]["eligible_lane_cells"], 1)
        self.assertEqual(report["summary"]["insufficient_lane_cells"], 1)
        self.assertEqual(report["selection_method"], "densest_cluster_median")
        lane_report = report["lane_cells"]["1/U/60/1"]
        self.assertEqual(
            lane_report["decision"],
            "eligible_cumulative_densest_cluster",
        )
        self.assertEqual(
            lane_report["selection_details"]["cluster_size"],
            15,
        )

        old = {"1": {"U": {"60": [0, 20, 70] + [0] * 7}}}
        blended, blend_report = blend_eligible_lane_updates(old, table2, masks)
        self.assertNotEqual(blended["1"]["U"]["60"][1], 20)
        self.assertEqual(blended["1"]["U"]["60"][2], 70)
        self.assertEqual(blend_report["lane_values_blended"], 1)

    def test_existing_road_expansion_seeds_only_qualified_lanes(self):
        old = {"1700240": {"D": {"60": [0, 20] + [0] * 8}}}
        table = {"1700240": {"U": {"61": [0, 50, 999] + [0] * 7}}}
        masks = {"1700240": {"U": {"61": [1]}}}
        updated, report = blend_eligible_lane_updates(
            old, table, masks, new_point_road_ids={"1700240"},
        )
        self.assertEqual(updated["1700240"]["U"]["61"], [0, 50] + [0] * 8)
        self.assertEqual(updated["1700240"]["D"], old["1700240"]["D"])
        self.assertEqual(report["new_experience_points_seeded"], 1)
        self.assertNotIn("U", old["1700240"])

    def test_existing_road_expansion_rejects_invalid_lane_mask(self):
        with self.assertRaisesRegex(ValueError, "invalid lane"):
            blend_eligible_lane_updates(
                {"1700240": {"D": {"60": [0] * 10}}},
                {"1700240": {"U": {"61": [0] * 10}}},
                {"1700240": {"U": {"61": [10]}}},
                new_point_road_ids={"1700240"},
            )

    def test_existing_road_expands_only_after_thirty_cumulative_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate, pool, old, output = [root / name for name in
                                            ["candidate.json", "pool.json", "old.json", "output.json"]]
            initial = {"1700240": {"D": {"60": [0, 20] + [0] * 8}}}
            old.write_text(json.dumps(initial))
            def samples(day, count):
                return {"roads": {"1700240": {"directions": {"U": {"61": [
                    {"date": day, "window_start": i * 600,
                     "flow": [0, 50] + [0] * 8, "metadata": {"capacity_lane_indexes": [1]}}
                    for i in range(count)
                ]}}}}}
            candidate.write_text(json.dumps(samples("2026-11-12", 29)))
            args = [str(candidate), str(pool), str(old), str(output)]
            before, _ = run_daily_pool_update(
                *args, min_sample_count=30, new_point_road_ids={"1700240"},
            )
            self.assertEqual(before, initial)
            candidate.write_text(json.dumps(samples("2026-11-13", 1)))
            after, report = run_daily_pool_update(
                *args, min_sample_count=30, new_point_road_ids={"1700240"},
            )
            self.assertEqual(after["1700240"]["U"]["61"], [0, 50] + [0] * 8)
            self.assertEqual(after["1700240"]["D"], initial["1700240"]["D"])
            self.assertEqual(report["blend"]["new_experience_points_seeded"], 1)
            repeated, replay_report = run_daily_pool_update(
                *args, min_sample_count=30, new_point_road_ids={"1700240"},
            )
            self.assertEqual(repeated, after)
            self.assertEqual(replay_report["days"]["2026-11-13"]["status"], "already_applied")

    def test_newly_qualified_lane_uses_provenance_instead_of_placeholder_zero(self):
        old = {"1700240": {"U": {"61": [0, 50, 0] + [0] * 7}}}
        table = {"1700240": {"U": {"61": [0, 0, 80] + [0] * 7}}}
        masks = {"1700240": {"U": {"61": [2]}}}
        for known, expected in [({"1700240/U/61": [1]}, 80),
                                ({"1700240/U/61": [1, 2]}, 16), (None, 16)]:
            with self.subTest(known=known):
                updated, _ = blend_eligible_lane_updates(
                    old, table, masks, new_point_road_ids={"1700240"},
                    seeded_point_lane_masks=known,
                )
                self.assertEqual(updated["1700240"]["U"]["61"][1], 50)
                self.assertEqual(updated["1700240"]["U"]["61"][2], expected)

    def test_separate_days_initialize_lanes_without_diluting_placeholder_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate, pool, old, output = [root / name for name in
                                            ["candidate.json", "pool.json", "old.json", "output.json"]]
            old.write_text(json.dumps({"1700240": {"D": {"60": [0, 20] + [0] * 8}}}))
            args = [str(candidate), str(pool), str(old), str(output)]
            for day, lane, value, expected in [
                ("2026-11-12", 1, 50, [0, 50, 0]),
                ("2026-11-13", 2, 80, [0, 50, 80]),
                ("2026-11-14", 2, 100, [0, 50, 84]),
            ]:
                flow = [0] * 10
                flow[lane] = value
                samples = [{"date": day, "window_start": i * 600, "flow": flow,
                            "metadata": {"capacity_lane_indexes": [lane]}} for i in range(30)]
                candidate.write_text(json.dumps({"roads": {"1700240": {
                    "directions": {"U": {"61": samples}}}}}))
                table, _ = run_daily_pool_update(
                    *args, min_sample_count=30, new_point_road_ids={"1700240"},
                )
                self.assertEqual(table["1700240"]["U"]["61"][:3], expected)
            state = json.loads(pool.read_text())["state"]
            self.assertEqual(state["seeded_point_lane_masks"]["1700240/U/61"], [1, 2])

    def test_mask_only_update_retains_older_points_and_respects_explicit_rollback(self):
        from lib.data_ANS.experience_pool import acknowledge_pool_publication

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate, pool, old, output = [root / name for name in
                                            ["candidate.json", "pool.json", "old.json", "output.json"]]
            points = {"60": [0, 30] + [0] * 8, "61": [0, 40] + [0] * 8}
            table = {"1700240": {"U": points}}
            old.write_text(json.dumps(table))
            sample = {"date": "2026-12-12", "window_start": 0, "flow": [0] * 10,
                      "metadata": {"capacity_lane_indexes": [2]}}
            candidate.write_text(json.dumps({"roads": {"1700240": {"directions": {"U": {"60": [sample]}}}}}))
            before = {"1700240/U/60": [1], "1700240/U/61": [1]}
            expected = {**before, "1700240/U/60": [1, 2]}

            def update():
                return run_daily_pool_update(
                    str(candidate), str(pool), str(old), str(output), min_sample_count=1,
                    new_point_road_ids={"1700240"}, authoritative_old_table=True,
                    active_seeded_point_lane_masks=before,
                )

            updated, first = update()
            self.assertEqual(updated, table)
            self.assertTrue(first["lane_masks_changed"])
            self.assertEqual(first["seeded_point_lane_masks"], expected)
            _, retry = update()
            self.assertTrue(retry["publication_recovery_required"])
            self.assertEqual(retry["seeded_point_lane_masks"], expected)
            acknowledge_pool_publication(str(pool), updated)
            _, rollback = update()
            self.assertFalse(rollback["publication_recovery_required"])
            self.assertEqual(rollback["seeded_point_lane_masks"], before)

    def test_eligible_blend_does_not_create_missing_time_point(self):
        old = {"1": {"U": {"60": [0, 20] + [0] * 8}}}
        table2 = {"1": {"U": {"61": [0, 40] + [0] * 8}}}
        masks = {"1": {"U": {"61": [1]}}}

        blended, report = blend_eligible_lane_updates(old, table2, masks)

        self.assertNotIn("61", blended["1"]["U"])
        self.assertEqual(blended, old)
        self.assertEqual(report["missing_old_or_p80_points"], 1)


if __name__ == "__main__":
    unittest.main()
