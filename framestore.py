"""只在画面真的发生变化时保存关键帧，并自动清理旧文件。

摄像头告警截图和独立录屏程序共用这套逻辑，避免长时间运行时
把 C 盘目录塞满成百上千张图片/视频。

判定方式：把当前帧与上一次保存的帧缩到小尺寸灰度图，算平均像素差；
差异超过阈值才算“有变化”。这样光线轻微抖动不会反复保存，
而有人走动、画面切换等明显变化会被记录下来。
"""
import os
import time

import cv2
import numpy as np

_SMALL = (160, 120)


def frame_diff(a, b):
    """返回两帧之间的平均像素差（0~255 之间，越大差别越明显）。"""
    if a is None or b is None:
        return 255.0
    try:
        ga = cv2.cvtColor(cv2.resize(a, _SMALL), cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(cv2.resize(b, _SMALL), cv2.COLOR_BGR2GRAY)
        return float(np.mean(np.abs(ga.astype(np.int16) - gb.astype(np.int16))))
    except Exception:
        return 255.0


class ChangeSaver:
    """变化才保存 + 数量上限的滚动关键帧记录器。

    threshold: 平均像素差超过该值才算变化，默认 10（0~255）。
    keep:      目录内同类文件最多保留多少个，超出自动删最旧的，默认 30。
    min_gap:   两次保存的最小间隔秒数，避免画面抖动时刷屏，默认 1.0。
    prefix:    文件名的固定前缀，用于区分不同来源、只清理自己产生的文件。
    """

    def __init__(self, directory, threshold=10, keep=30, min_gap=1.0,
                 prefix="frame"):
        self.directory = directory
        self.threshold = float(threshold)
        self.keep = max(1, int(keep))
        self.min_gap = float(min_gap)
        self.prefix = prefix
        self.last_frame = None
        self.last_save_time = 0.0
        self.saved_count = 0
        self.skipped_count = 0

    def changed(self, frame):
        """只看是否变化，不保存。供需要先判断再决定调用方使用。"""
        diff = frame_diff(self.last_frame, frame)
        return diff >= self.threshold

    def save(self, frame, ext=".jpg", quality=88):
        """有变化且过了最小间隔则保存一帧，返回文件路径；否则返回 None。"""
        now = time.time()
        if self.last_frame is not None:
            diff = frame_diff(self.last_frame, frame)
            if diff < self.threshold or (now - self.last_save_time) < self.min_gap:
                self.skipped_count += 1
                return None
        path = self._write(frame, ext, quality)
        if path is None:
            return None
        self.last_frame = frame.copy()
        self.last_save_time = now
        self.saved_count += 1
        self._trim()
        return path

    def force_save(self, frame, ext=".jpg", quality=88):
        """不比较变化，直接保存一帧（用于用户手动拍照等重要画面）。"""
        path = self._write(frame, ext, quality)
        if path is not None:
            self.last_frame = frame.copy()
            self.last_save_time = time.time()
            self.saved_count += 1
            self._trim()
        return path

    def _write(self, frame, ext, quality):
        try:
            os.makedirs(self.directory, exist_ok=True)
            # 加毫秒，避免同一秒内多次保存互相覆盖
            name = (time.strftime(f"{self.prefix}_%Y%m%d_%H%M%S") +
                    f"_{int(time.time() * 1000) % 1000:03d}" + ext)
            path = os.path.join(self.directory, name)
            if ext.lower() in (".jpg", ".jpeg"):
                cv2.imwrite(path, frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            else:
                cv2.imwrite(path, frame)
            return path if os.path.exists(path) else None
        except Exception:
            return None

    def _trim(self):
        """只清理本前缀的文件，保留最新的 keep 个，其余删除。"""
        try:
            files = [os.path.join(self.directory, f)
                     for f in os.listdir(self.directory)
                     if f.startswith(self.prefix + "_")]
            files = [f for f in files if os.path.isfile(f)]
            if len(files) <= self.keep:
                return 0
            files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            removed = 0
            for old in files[self.keep:]:
                try:
                    os.remove(old)
                    removed += 1
                except Exception:
                    pass
            return removed
        except Exception:
            return 0
