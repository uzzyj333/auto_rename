# -*- coding: utf-8 -*-
"""Emos 文件名识别接口与 Telegram 搜索 / 选集分页回归测试"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.video_organizer.core.emos_client import EmosApiError, EmosClient
from src.video_organizer.core.online_upload import OnlineUploadService
from src.video_organizer.core.telegram_bot import TelegramBotService


class _FakeRenamer:
    def __init__(self, metadata):
        self.metadata = metadata

    def extract_metadata(self, file_path):
        return dict(self.metadata)


class _RecognizeClient:
    def __init__(self, payload=None, error=None):
        self.payload = payload or {}
        self.error = error
        self.recognize_calls = []
        self.get_video_id_calls = []

    def recognize_video(self, file_name, provider="binary"):
        self.recognize_calls.append((file_name, provider))
        if self.error:
            raise self.error
        return dict(self.payload)

    def get_video_id(self, *args, **kwargs):
        self.get_video_id_calls.append((args, kwargs))
        return {
            "title": "死有对证",
            "video_type": "tv",
            "item_type": "vl",
            "item_id": "vl-fallback",
            "episode_info": {
                "item_type": "ve",
                "item_id": "ve-fallback",
                "episode_title": "第 1 集",
                "season_number": 1,
                "episode_number": 1,
            },
        }

    def get_video_tree(self, *args, **kwargs):
        raise AssertionError("命中新识别接口后不应再查目录树")


class _TmdbMismatchClient(_RecognizeClient):
    def search_videos_page(self, video_id=None, **kwargs):
        if video_id not in (None, ""):
            return {
                "items": [{"video_id": video_id, "tmdb_id": 999}],
                "total": 1,
            }
        return {"items": [], "total": 0}

    def get_video_tree(self, *args, **kwargs):
        return []


class TestEmosRecognizeClient(unittest.TestCase):
    def test_recognize_video_sends_file_name_and_provider(self):
        client = EmosClient(base_url="https://emos.best", auth_token="t")
        payload = {"item_type": "ve", "item_id": 1034, "video_type": "tv"}
        client._json = MagicMock(return_value=payload)

        result = client.recognize_video(r"E:\videos\雪中悍刀行.S01E01.mkv")

        self.assertEqual(result, payload)
        client._json.assert_called_once_with(
            "GET",
            "/api/upload/video/recognize",
            params={
                "file_name": "雪中悍刀行.S01E01.mkv",
                "provider": "binary",
            },
        )

    def test_search_videos_page_keeps_pagination_metadata(self):
        client = EmosClient(base_url="https://emos.best", auth_token="t")
        payload = {
            "page": 2,
            "page_size": 20,
            "total": 45,
            "items": [{"video_id": 7, "video_title": "雪中悍刀行"}],
        }
        client._json = MagicMock(return_value=payload)

        result = client.search_videos_page(title="雪中悍刀行", page=2, page_size=20)

        self.assertEqual(result["total"], 45)
        self.assertEqual(result["items"], payload["items"])
        client._json.assert_called_once_with(
            "GET",
            "/api/video/search",
            params={
                "title": "雪中悍刀行",
                "with_media": 1,
                "page": 2,
                "page_size": 20,
            },
        )


class TestOnlineRecognizeUsesEmosFilenameApi(unittest.TestCase):
    def _service(self, tmp, metadata, client):
        path = Path(tmp) / "雪中悍刀行.2021.S01E01.1080p.mkv"
        path.write_bytes(b"0")
        service = OnlineUploadService()
        service.configure(
            {
                "emos": {"auth_token": "t", "base_url": "https://emos.best"},
                "online_upload": {"video_root": tmp},
            }
        )
        service.get_renamer = lambda: _FakeRenamer(metadata)
        service.get_client = lambda: client
        return service, path

    def test_tv_recognize_result_is_used_before_tmdb_and_tree(self):
        payload = {
            "file_type": "video",
            "video_id": 1002,
            "video_title": "雪中悍刀行",
            "video_type": "tv",
            "date_air": "2021-12-15",
            "video_season_id": 1001,
            "video_season_title": "第 1 季",
            "video_season_number": 1,
            "video_episode_id": 1034,
            "video_episode_title": "第 1 集",
            "video_episode_number": 1,
            "item_type": "ve",
            "item_id": 1034,
        }
        metadata = {
            "title": "雪中悍刀行",
            "show_name": "雪中悍刀行",
            "media_type": "tv",
            "season": 1,
            "episode": 1,
            "tmdb_id": "123",
        }
        client = _RecognizeClient(payload=payload)
        with tempfile.TemporaryDirectory() as tmp:
            service, path = self._service(tmp, metadata, client)
            with patch(
                "src.video_organizer.core.mapping_store.TargetMappingStore.resolve",
                return_value=None,
            ):
                result = service.recognize(str(path))

        self.assertIsNotNone(result["match"])
        self.assertEqual(result["match"]["item_type"], "ve")
        self.assertEqual(result["match"]["item_id"], "1034")
        self.assertEqual(result["match"]["kind"], "episode")
        self.assertEqual(result["match"]["season_number"], 1)
        self.assertEqual(result["match"]["episode_number"], 1)
        self.assertEqual(client.recognize_calls, [(path.name, "binary")])
        self.assertEqual(client.get_video_id_calls, [])

    def test_422_recognize_falls_back_to_tmdb(self):
        metadata = {
            "title": "死有对证",
            "show_name": "死有对证",
            "media_type": "tv",
            "season": 1,
            "episode": 1,
            "tmdb_id": "456",
        }
        client = _RecognizeClient(
            error=EmosApiError("HTTP 422", 422, '{"message":"未找到对应的视频"}')
        )
        with tempfile.TemporaryDirectory() as tmp:
            service, path = self._service(tmp, metadata, client)
            with patch(
                "src.video_organizer.core.mapping_store.TargetMappingStore.resolve",
                return_value=None,
            ):
                result = service.recognize(str(path))

        self.assertIsNotNone(result["match"])
        self.assertEqual(result["match"]["item_id"], "ve-fallback")
        self.assertEqual(len(client.get_video_id_calls), 1)

    def test_direct_recognize_is_rejected_when_tmdb_id_differs(self):
        payload = {
            "video_id": 1002,
            "video_title": "雪中悍刀行",
            "video_type": "tv",
            "video_season_number": 1,
            "video_episode_number": 1,
            "item_type": "ve",
            "item_id": 1034,
        }
        metadata = {
            "title": "雪中悍刀行动漫",
            "show_name": "雪中悍刀行动漫",
            "media_type": "tv",
            "season": 1,
            "episode": 1,
            "tmdb_id": "123",
        }
        client = _TmdbMismatchClient(payload=payload)
        with tempfile.TemporaryDirectory() as tmp:
            service, path = self._service(tmp, metadata, client)
            with patch(
                "src.video_organizer.core.mapping_store.TargetMappingStore.resolve",
                return_value=None,
            ):
                result = service.recognize(str(path))

        self.assertIsNone(result["match"])
        self.assertIn("TMDB ID", result["error"])
        self.assertIn("不一致", result["error"])


class TestAmbiguousSameTitle(unittest.TestCase):
    def setUp(self):
        self.service = OnlineUploadService()

    @staticmethod
    def _show(item_id, year, tmdb_id=None):
        return {
            "title": "雪中悍刀行",
            "video_type": "tv",
            "item_type": "vl",
            "item_id": item_id,
            "tmdb_id": tmdb_id,
            "date_air": f"{year}-12-15",
            "seasons": [
                {
                    "season_number": 1,
                    "season_title": "第 1 季",
                    "date_air": f"{year}-12-15",
                    "item_type": "vs",
                    "item_id": f"vs-{item_id}",
                    "episodes": [
                        {
                            "episode_number": 1,
                            "episode_title": "第 1 集",
                            "item_type": "ve",
                            "item_id": f"ve-{item_id}",
                        }
                    ],
                }
            ],
        }

    def test_multiple_same_title_works_are_not_auto_selected(self):
        match = self.service.pick_target(
            [self._show("tv", 2021), self._show("anime", 2021)],
            1,
            1,
            "tv",
            title="雪中悍刀行",
        )
        self.assertIsNone(match)

    def test_year_still_disambiguates_same_title_works(self):
        match = self.service.pick_target(
            [self._show("tv", 2021), self._show("anime", 2024)],
            1,
            1,
            "tv",
            year=2024,
            title="雪中悍刀行",
        )
        self.assertIsNotNone(match)
        self.assertEqual(match["item_id"], "ve-anime")

    def test_tmdb_id_disambiguates_same_title_and_same_year(self):
        match = self.service.pick_target(
            [
                self._show("tv", 2021, tmdb_id=1001),
                self._show("anime", 2021, tmdb_id=2002),
            ],
            1,
            1,
            "tv",
            year=2021,
            title="雪中悍刀行",
            tmdb_id="2002",
        )
        self.assertIsNotNone(match)
        self.assertEqual(match["item_id"], "ve-anime")

    def test_same_title_and_same_year_without_tmdb_is_ambiguous(self):
        match = self.service.pick_target(
            [self._show("tv", 2021), self._show("anime", 2021)],
            1,
            1,
            "tv",
            year=2021,
            title="雪中悍刀行",
        )
        self.assertIsNone(match)


class TestSearchTargetsCatalogMerge(unittest.TestCase):
    class _PagedCatalogClient:
        def __init__(self):
            self.search_calls = []

        def get_video_tree(self, video_type=None, title=None, todb_id=None):
            return [
                {
                    "title": "雪中悍刀行",
                    "video_type": "tv",
                    "item_type": "vl",
                    "item_id": "tree",
                    "seasons": [],
                }
            ]

        def search_videos_page(
            self, video_type=None, title=None, todb_id=None, page=1, page_size=50
        ):
            self.search_calls.append((page, page_size))
            items = [
                {"video_id": "tree", "video_title": "雪中悍刀行", "video_type": "tv"}
            ]
            if page == 1:
                items.extend(
                    {
                        "video_id": str(index),
                        "video_title": f"雪中悍刀行 {index}",
                        "video_type": "tv",
                    }
                    for index in range(1, 21)
                )
            return {"items": items, "total": 21, "page": page, "page_size": page_size}

        def get_seasons(self, video_id):
            return []

    def test_catalog_results_are_merged_and_deduplicated(self):
        client = self._PagedCatalogClient()
        service = OnlineUploadService()
        with patch.object(OnlineUploadService, "get_client", lambda self: client):
            results = service.search_targets(video_type="tv", title="雪中悍刀行")

        item_ids = [item["item_id"] for item in results]
        self.assertEqual(item_ids[0], "tree")
        self.assertEqual(len(item_ids), 21)
        self.assertEqual(len(item_ids), len(set(item_ids)))
        self.assertEqual(client.search_calls, [(1, 50)])


class TestTelegramFlowPaging(unittest.TestCase):
    def setUp(self):
        self.bot = TelegramBotService()
        self.sent = []
        self.bot._send_keyboard = self._capture
        self.bot._load_season_episodes = lambda video, season: list(
            season.get("episodes") or []
        )

    def _capture(
        self, chat_id, text, rows, edit_message_id=None, context=None, reply_to=None
    ):
        self.sent.append({"chat_id": chat_id, "text": text, "rows": rows})
        return 1

    def test_search_results_are_paged_instead_of_cut_at_eight(self):
        candidates = [
            {
                "title": f"雪中悍刀行 {index}",
                "video_type": "tv",
                "item_type": "vl",
                "item_id": str(index),
                "seasons": [],
            }
            for index in range(20)
        ]
        self.bot._send_search_results(
            "1", {"file_path": "/x.mkv"}, candidates, "雪中悍刀行"
        )
        rows = self.sent[0]["rows"]
        work_buttons = [
            button
            for row in rows
            for button in row
            if button.get("callback_data", "").startswith("fx:work:")
        ]
        self.assertEqual(len(work_buttons), 8)
        self.assertIn("找到 20 个结果（第 1/3 页）", self.sent[0]["text"])

        self.sent.clear()
        self.bot._send_search_results(
            "1", {"file_path": "/x.mkv"}, candidates, "雪中悍刀行", page=2
        )
        work_buttons = [
            button
            for row in self.sent[0]["rows"]
            for button in row
            if button.get("callback_data", "").startswith("fx:work:")
        ]
        self.assertEqual(len(work_buttons), 4)

    def test_episode_list_is_paged_below_telegram_keyboard_limit(self):
        episodes = [
            {
                "episode_number": index,
                "episode_title": f"第 {index} 集",
                "item_type": "ve",
                "item_id": f"ve-{index}",
            }
            for index in range(1, 121)
        ]
        payload = {
            "context": {"file_path": "/x.mkv"},
            "video": {"title": "雪中悍刀行", "item_id": "vl"},
            "season": {
                "season_number": 1,
                "season_title": "第 1 季",
                "item_type": "vs",
                "item_id": "vs",
                "episodes": episodes,
            },
            "title": "雪中悍刀行",
            "media_type": "tv",
        }
        self.bot._send_season_choices("1", payload)
        episode_buttons = [
            button
            for row in self.sent[0]["rows"]
            for button in row
            if button.get("callback_data", "").startswith("fx:ep:")
        ]
        self.assertEqual(len(episode_buttons), 48)
        self.assertIn("共 120 集（第 1/3 页）", self.sent[0]["text"])

        self.sent.clear()
        payload["episode_page"] = 2
        self.bot._send_season_choices("1", payload)
        episode_buttons = [
            button
            for row in self.sent[0]["rows"]
            for button in row
            if button.get("callback_data", "").startswith("fx:ep:")
        ]
        self.assertEqual(len(episode_buttons), 24)

    def test_tree_episodes_are_merged_with_full_api_list(self):
        bot = TelegramBotService()
        tree_episodes = [
            {
                "episode_number": index,
                "episode_title": f"树内第 {index} 集",
                "item_type": "ve",
                "item_id": f"tree-{index}",
            }
            for index in range(1, 101)
        ]
        api_episodes = [
            {
                "season_number": 1,
                "episode_number": index,
                "episode_title": f"接口第 {index} 集",
                "item_type": "ve",
                "item_id": f"api-{index}",
            }
            for index in range(1, 121)
        ]
        with patch.object(
            bot,
            "_fetch_tree",
            return_value=[
                {
                    "item_id": "vl",
                    "seasons": [
                        {
                            "season_number": 1,
                            "item_id": "vs",
                            "episodes": tree_episodes,
                        }
                    ],
                }
            ],
        ), patch.object(bot, "_load_episodes_via_api", return_value=api_episodes):
            episodes = bot._load_season_episodes(
                {"item_id": "vl"}, {"item_id": "vs", "season_number": 1}
            )

        self.assertEqual(len(episodes), 120)
        self.assertEqual(episodes[-1]["episode_number"], 120)
        self.assertEqual(episodes[-1]["item_id"], "api-120")


if __name__ == "__main__":
    unittest.main()
