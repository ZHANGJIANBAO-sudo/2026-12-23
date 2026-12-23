"""本地监控主程序。

运行: python main.py
手动触发模式: 窗口内按空格键；退出: ESC
测试模式(无摄像头): python main.py --test 图片路径
"""
import os
import sys
import time
from datetime import datetime
import cv2
import config
from detector import TriggerDetector
from analyzer import analyze
from notifier import notify


def save_frame(frame):
    """保存触发帧到本地（可选）。"""
    if not config.ENABLE_SAVE:
        return None
    os.makedirs(config.SAVE_DIR, exist_ok=True)
    name = datetime.now().strftime("%Y%m%d_%H%M%S") + ".jpg"
    path = os.path.join(config.SAVE_DIR, name)
    cv2.imwrite(path, frame)
    return path


def handle_trigger(frame, reason):
    """触发后：保存 → （按自定义条件）分析 → 通知。"""
    path = save_frame(frame)
    print(f"[main] 触发: {reason} -> 正在分析...")
    condition = config.TRIGGER_CONDITION or None
    try:
        satisfied, result = analyze(path if path else frame, reason, condition)
    except Exception as e:
        satisfied, result = True, f"（分析失败）{e}\n请检查 .env 中的 LLM 配置。"
        print(f"[main] 分析出错: {e}")

    if condition and not satisfied:
        print(f"[main] 不满足自定义条件，跳过告警。（条件: {condition}）")
        return
    notify(reason, result, path)


def run_camera():
    cap = cv2.VideoCapture(config.CAMERA_INDEX)
    if not cap.isOpened():
        print("[main] 无法打开摄像头。请检查 CAMERA_INDEX，或改用 --test 模式。")
        return
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, config.FRAME_WIDTH)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, config.FRAME_HEIGHT)
    cap.set(cv2.CAP_PROP_FPS, config.FPS)

    det = TriggerDetector()
    print(f"[main] 启动，模式={det.mode}。窗口内 ESC 退出，空格手动触发。")
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                print("[main] 读取帧失败，退出。")
                break

            triggered, reason = det.check(frame)
            if triggered:
                handle_trigger(frame.copy(), reason)

            if config.SHOW_WINDOW:
                cv2.imshow("Monitor", det.overlay(frame.copy()))
                key = cv2.waitKey(1) & 0xFF
                if key == 27:  # ESC
                    break
                elif key == 32 and det.mode == "manual":  # 空格
                    t, r = det.manual_trigger()
                    if t:
                        handle_trigger(frame.copy(), r)
            # 降低 CPU 占用
            time.sleep(0.01)
    finally:
        cap.release()
        cv2.destroyAllWindows()


def run_test(image_path):
    print(f"[main] 测试模式，使用图片: {image_path}")
    if not os.path.exists(image_path):
        print("[main] 图片不存在")
        return
    img = cv2.imread(image_path)
    handle_trigger(img, "测试图片")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--test":
        run_test(sys.argv[2])
    else:
        run_camera()
