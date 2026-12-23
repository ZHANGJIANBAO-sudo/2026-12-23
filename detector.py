"""触发检测：判断哪一帧该被截下来送去分析。
三种模式：motion(画面突变) / interval(定时) / manual(空格键)。"""
import time
import cv2
import numpy as np
import config


class TriggerDetector:
    def __init__(self):
        self.mode = config.TRIGGER_MODE
        self.prev_frame = None
        self.stable_count = 0
        self.last_trigger_time = 0.0
        self.last_interval_time = time.time()
        self.motion_level = 0.0

    def _cooldown_ok(self):
        return (time.time() - self.last_trigger_time) >= config.MOTION_COOLDOWN

    def _mark_trigger(self):
        self.last_trigger_time = time.time()
        self.last_interval_time = time.time()

    def check(self, frame):
        """返回 (是否触发, 触发原因)。frame 为 BGR 原始帧。"""
        if self.mode in ("interval", "ai_poll"):
            interval = (config.AI_POLL_SECONDS if self.mode == "ai_poll"
                        else config.INTERVAL_SECONDS)
            if (time.time() - self.last_interval_time) >= interval:
                self._mark_trigger()
                label = ("AI 定时巡检（按自定义条件）" if self.mode == "ai_poll"
                         else f"定时截帧（每 {interval} 秒）")
                return True, label
            return False, ""

        if self.mode == "motion":
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (21, 21), 0)
            if self.prev_frame is not None:
                diff = cv2.absdiff(self.prev_frame, gray)
                _, thresh = cv2.threshold(
                    diff, 25, 255, cv2.THRESH_BINARY
                )
                area = int(np.count_nonzero(thresh))
                self.motion_level = area
                if area > config.MOTION_SENSITIVITY and self._cooldown_ok():
                    self.stable_count += 1
                    if self.stable_count >= config.STABLE_FRAMES:
                        self.stable_count = 0
                        self._mark_trigger()
                        return True, f"检测到画面突变（变化面积 {area} 像素）"
                else:
                    self.stable_count = 0
            self.prev_frame = gray
            return False, ""

        # manual 模式在主循环里通过按键处理
        return False, ""

    def manual_trigger(self):
        if self._cooldown_ok():
            self._mark_trigger()
            return True, "手动触发（空格键）"
        return False, ""

    def overlay(self, frame):
        """在画面上叠加状态文字（仅在显示窗口时调用）。"""
        cv2.putText(
            frame,
            f"mode={self.mode}  motion={int(self.motion_level)}",
            (10, 24),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (0, 255, 0),
            2,
        )
        cv2.putText(
            frame,
            "SPACE=trigger  ESC=quit",
            (10, frame.shape[0] - 12),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (255, 255, 255),
            1,
        )
        return frame
