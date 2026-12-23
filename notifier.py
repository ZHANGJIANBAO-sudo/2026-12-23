"""通知推送：控制台 / 本地截图 / Server酱微信 / 邮件。按需在 .env 开启。"""
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime
import requests
import config


def _stamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def notify(trigger_reason, analysis, image_path=None):
    title = f"[监控告警] {trigger_reason}"
    body = f"时间：{_stamp()}\n触发：{trigger_reason}\n\n{analysis}"

    if config.ENABLE_CONSOLE:
        print("\n" + "=" * 60)
        print(title)
        print("-" * 60)
        print(analysis)
        print("=" * 60 + "\n")

    if config.ENABLE_SAVE and image_path:
        print(f"[notifier] 截图已保存: {image_path}")

    if config.ENABLE_SERVERCHAN:
        _serverchan(title, body)

    if config.ENABLE_EMAIL:
        _email(title, body, image_path)


def _serverchan(title, body):
    if not config.SERVERCHAN_KEY:
        print("[notifier] Server酱已开启但未填 SERVERCHAN_KEY，跳过")
        return
    try:
        url = f"https://sctapi.ftqq.com/{config.SERVERCHAN_KEY}.send"
        r = requests.post(url, data={"title": title, "desp": body}, timeout=15)
        print(f"[notifier] Server酱推送: {r.status_code}")
    except Exception as e:
        print(f"[notifier] Server酱推送失败: {e}")


def _email(title, body, image_path):
    if not all([config.SMTP_HOST, config.SMTP_USER, config.SMTP_PASS, config.EMAIL_TO]):
        print("[notifier] 邮件已开启但配置不全，跳过")
        return
    try:
        msg = MIMEMultipart()
        msg["From"] = config.SMTP_USER
        msg["To"] = config.EMAIL_TO
        msg["Subject"] = title
        msg.attach(MIMEText(body, "plain", "utf-8"))
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
            s.login(config.SMTP_USER, config.SMTP_PASS)
            s.send_message(msg)
        print("[notifier] 邮件已发送")
    except Exception as e:
        print(f"[notifier] 邮件发送失败: {e}")
