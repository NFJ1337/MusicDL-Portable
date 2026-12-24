"""无界面冒烟测试：验证后端入口、7 个音乐源和桌面模块可正常加载。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = PROJECT_ROOT / "examples" / "claudeai-modern-web-music-player"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="musicdl-smoke-") as temp_dir:
        temp = Path(temp_dir)
        os.environ["MUSICDL_SETTINGS_FILE"] = str(temp / "settings.json")
        os.environ["MUSICDL_DOWNLOAD_DIR"] = str(temp / "downloads")
        os.environ["MUSICDL_DEFAULT_DOWNLOAD_DIR"] = str(temp / "downloads")
        os.environ["MUSICDL_RESOLVE_CACHE_FILE"] = str(temp / "resolve-cache.json")
        sys.path.insert(0, str(EXAMPLE_DIR))

        import app as backend
        import desktop

        client = backend.app.test_client()
        checks: dict[str, int] = {}
        for path in ("/", "/api/sources", "/api/settings", "/api/downloads"):
            response = client.get(path)
            checks[path] = response.status_code
            assert response.status_code == 200, (path, response.status_code)

        sources = client.get("/api/sources").get_json()
        assert len(sources) == 7, sources
        assert [item["id"] for item in sources if item["default"]] == [
            "NeteaseMusicClient",
            "QQMusicClient",
            "KugouMusicClient",
        ]

        html = client.get("/").get_data(as_text=True)
        assert "Kitty的音乐站" in html
        assert desktop.WINDOW_TITLE == "Kitty的音乐站 - Kitty Music"

        print(
            json.dumps(
                {
                    "checks": checks,
                    "sources": len(sources),
                    "defaults": [item["short"] for item in sources if item["default"]],
                },
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
