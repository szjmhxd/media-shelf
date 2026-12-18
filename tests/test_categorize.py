"""分类归档与空目录清理逻辑自检（不依赖 PySide6，可直接 python -m unittest 跑）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mediashelf import categorize, cleanup, organizer


class CategorizeTest(unittest.TestCase):
    def test_cross_type_earliest_tv_wins(self):
        # 爱情公寓：电视剧 2009 早于电影 2018 → 归电视剧，电影放 Collection/电影
        mapping = categorize.plan_folders(
            [
                ("爱情公寓 (2009)", "电视剧", "2009"),
                ("爱情公寓 (2018)", "电影", "2018"),
            ]
        )
        self.assertEqual(mapping["爱情公寓 (2009)"][0], "电视剧/爱情公寓 Collection/爱情公寓 (2009)")
        self.assertEqual(mapping["爱情公寓 (2018)"][0], "电视剧/爱情公寓 Collection/电影/爱情公寓 (2018)")

    def test_cross_type_earliest_anime_wins(self):
        # 碧蓝之海：动漫 2018 早于电影 2020 → 归动漫，电影放 Collection/电影
        mapping = categorize.plan_folders(
            [
                ("碧蓝之海 (2018)", "动漫", "2018"),
                ("碧蓝之海 (2020)", "电影", "2020"),
            ]
        )
        self.assertEqual(mapping["碧蓝之海 (2018)"][0], "动漫/碧蓝之海 Collection/碧蓝之海 (2018)")
        self.assertEqual(mapping["碧蓝之海 (2020)"][0], "动漫/碧蓝之海 Collection/电影/碧蓝之海 (2020)")

    def test_single_item_category(self):
        mapping = categorize.plan_folders([("灰姑娘 (2015)", "电影", "2015")])
        self.assertEqual(mapping["灰姑娘 (2015)"][0], "电影/灰姑娘 (2015)")

    def test_record_type(self):
        root = Path(r"E:\lib\影视")
        self.assertEqual(
            categorize.record_type({"path": str(root / "动漫" / "穿靴子的猫" / "a.mkv"), "kind": "movie"}, root),
            "动漫",
        )
        self.assertEqual(
            categorize.record_type({"path": str(root / "电视剧" / "爱情公寓大电影" / "a.mp4"), "kind": "movie"}, root),
            "电影",
        )
        self.assertEqual(
            categorize.record_type({"path": str(root / "电视剧" / "x" / "01.mkv"), "kind": "tv"}, root),
            "电视剧",
        )
        self.assertEqual(
            categorize.record_type({"path": str(root / "电影" / "y" / "a.mkv"), "kind": "movie"}, root),
            "电影",
        )

    def test_apply_to_plan_rewrites_ops_and_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec_tv = {
                "path": str(root / "电视剧" / "爱情公寓" / "S01E01.mkv"),
                "kind": "tv",
                "meta": {"cn": "爱情公寓", "year": "2009"},
                "target": str(root / "爱情公寓 (2009)" / "Season 01" / "爱情公寓.S01E01.mkv"),
            }
            rec_movie = {
                "path": str(root / "电视剧" / "爱情公寓大电影.mp4"),
                "kind": "movie",
                "meta": {"cn": "爱情公寓", "year": "2018"},
                "target": str(root / "爱情公寓 (2018)" / "爱情公寓 (2018).mp4"),
            }
            ops = [
                organizer.Op("move", rec_tv["path"], rec_tv["target"], "改名/归档"),
                organizer.Op("move", rec_movie["path"], rec_movie["target"], "改名/归档"),
            ]
            new_ops = categorize.apply_to_plan(ops, [rec_tv, rec_movie], root)
            self.assertEqual(
                new_ops[0].dst,
                str(root / "电视剧" / "爱情公寓 Collection" / "爱情公寓 (2009)" / "Season 01" / "爱情公寓.S01E01.mkv"),
            )
            self.assertEqual(
                new_ops[1].dst,
                str(root / "电视剧" / "爱情公寓 Collection" / "电影" / "爱情公寓 (2018)" / "爱情公寓 (2018).mp4"),
            )
            self.assertTrue(rec_tv["target"].startswith(str(root / "电视剧" / "爱情公寓 Collection")))


class CleanEmptyFoldersTest(unittest.TestCase):
    def test_removes_only_empty_and_keeps_protected_top(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "电影" / "灰姑娘 (2015)").mkdir(parents=True)
            (root / "电影" / "灰姑娘 (2015)" / "a.mkv").write_bytes(b"x")
            (root / "电视剧" / "旧目录" / "子空目录").mkdir(parents=True)
            (root / "空壳 (2015)").mkdir()
            (root / "动漫").mkdir()  # 一级分类目录受保护

            result = cleanup.remove_empty_folders(root, protect_top=categorize.CATEGORY_DIRS)
            self.assertFalse((root / "电视剧" / "旧目录").exists())
            self.assertFalse((root / "空壳 (2015)").exists())
            self.assertTrue((root / "动漫").exists())
            self.assertTrue((root / "电影" / "灰姑娘 (2015)" / "a.mkv").exists())
            self.assertEqual(result.ok, 3)
            self.assertEqual(len(result.failed), 0)


if __name__ == "__main__":
    unittest.main()