# -*- coding: utf-8 -*-
"""冒烟测试：不依赖任何外部数据，验证「建库 → 写入同步包 → 人工校对不被覆盖」。

    python smoke_test.py

CI 也跑这个脚本。
"""
import tempfile
from pathlib import Path

import db
import importer

BUNDLE = {
    "version": 1,
    "speakers": [{"name": "测试说话人", "seed": "测试说话人", "avatar": None}],
    "videos": [{
        "id": "av1_p1", "av": "1", "bvid": "BV1xx411c7mD", "page": 1,
        "title": "测试视频", "date": "2021-01", "duration_sec": 60.0, "chars": 10,
        "status": "transcribed", "summary": "测试总结",
        "bili_embed": "https://player.bilibili.com/player.html?bvid=BV1xx411c7mD&page=1",
        "bili_page_url": "https://www.bilibili.com/video/BV1xx411c7mD/", "src_mtime": None,
    }],
    "segments": [{"video_id": "av1_p1", "seq": 0, "start_sec": 0.0, "end_sec": 3.0,
                  "text": "第一条字幕", "raw": None, "spk": "0"}],
    "video_speakers": [{"video_id": "av1_p1", "spk": "0", "speaker_name": "测试说话人"}],
}


def main():
    tmp = Path(tempfile.mkdtemp())
    conn = db.connect(str(tmp / "test.sqlite3"))
    db.init_db(conn)

    stats = importer.apply_bundle(conn, BUNDLE)
    assert stats["videos"] == 1, stats
    assert stats["segments"] == 1, stats
    assert conn.execute("SELECT COUNT(*) FROM speakers").fetchone()[0] == 1

    # 人工校对过的字幕：再次同步不能被覆盖
    conn.execute("UPDATE segments SET text='人工校对', edited=1"
                 " WHERE video_id='av1_p1' AND seq=0")
    conn.commit()
    stats2 = importer.apply_bundle(conn, BUNDLE)
    assert stats2["segments_kept"] == 1, stats2
    text = conn.execute("SELECT text FROM segments"
                        " WHERE video_id='av1_p1' AND seq=0").fetchone()[0]
    assert text == "人工校对", text

    # 人工指定的说话人映射也不能被覆盖
    conn.execute("UPDATE video_speakers SET edited=1 WHERE video_id='av1_p1'")
    conn.commit()
    stats3 = importer.apply_bundle(conn, BUNDLE)
    assert stats3["video_speakers_kept"] == 1, stats3

    conn.close()
    print("冒烟测试通过：建库 / 导入 / 校对保护 都正常")


if __name__ == "__main__":
    main()