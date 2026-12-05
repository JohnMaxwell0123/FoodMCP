"""
B 站登录凭据扫码刷新工具

使用 bilibili-api 官方 Web 二维码登录流程生成二维码（终端打印 + data/bilibili_qr.png），
扫码确认后将新取得的 SESSDATA / bili_jct / buvid3 原位写回 .env（不打印任何密钥内容）。

用法:
  python -m scripts.refresh_bilibili_cookie
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import click
from bilibili_api import login_v2
from loguru import logger

from config.settings import PROJECT_ROOT, settings


def update_env_credentials(env_path: Path, updates: dict[str, str]) -> None:
    """原位更新 .env 中的指定键，保留注释、顺序与其余变量；缺失键追加至文件末尾"""
    clean_updates = {k: v for k, v in updates.items() if v}
    if not clean_updates:
        return

    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(clean_updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={val}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


async def _qr_login_and_save(env_path: Path, timeout_seconds: int = 180) -> bool:
    qr = login_v2.QrCodeLogin(platform=login_v2.QrCodeLoginChannel.WEB)
    await qr.generate_qrcode()

    qr_img_path = settings.data_dir / "bilibili_qr.png"
    qr_img_path.parent.mkdir(parents=True, exist_ok=True)
    pic = qr.get_qrcode_picture()
    if pic is not None and hasattr(pic, "to_file"):
        pic.to_file(str(qr_img_path))

    click.echo("请使用哔哩哔哩手机 App 扫描下方二维码登录：")
    click.echo(qr.get_qrcode_terminal())
    click.echo(f"（二维码图片已同时保存至 {qr_img_path}）")

    elapsed = 0
    last_state = None
    while elapsed < timeout_seconds:
        state = await qr.check_state()
        if state != last_state:
            if state == login_v2.QrCodeLoginEvents.CONF:
                click.echo("已扫码，请在手机端点击确认登录...")
            last_state = state
        if state == login_v2.QrCodeLoginEvents.DONE:
            cred = qr.get_credential()
            buvid3 = getattr(cred, "buvid3", "") or ""
            if not buvid3:
                try:
                    buvid3 = str(await login_v2.get_buvid() or "")
                except Exception as e:
                    logger.debug(f"自动获取 buvid3 失败，将保留现有值: {e}")

            updates = {
                "BILIBILI_SESSDATA": str(getattr(cred, "sessdata", "") or ""),
                "BILIBILI_BILI_JCT": str(getattr(cred, "bili_jct", "") or ""),
            }
            if buvid3:
                updates["BILIBILI_BUVID3"] = buvid3
            update_env_credentials(env_path, updates)
            click.echo(f"B 站凭据已更新并写入 {env_path}（已隐藏密钥内容）")
            return True
        if state == login_v2.QrCodeLoginEvents.TIMEOUT:
            click.echo("二维码已过期，请重新运行脚本。", err=True)
            return False
        await asyncio.sleep(2)
        elapsed += 2

    click.echo("等待扫码超时，请重新运行脚本。", err=True)
    return False


@click.command()
@click.option(
    "--env-file",
    type=click.Path(path_type=Path),
    default=PROJECT_ROOT / ".env",
    show_default=True,
    help="需要更新的 .env 文件路径",
)
@click.option("--timeout", default=180, type=int, show_default=True, help="等待扫码超时时间（秒）")
def main(env_file: Path, timeout: int) -> None:
    """使用 B 站官方扫码登录刷新本地 .env Cookie 凭据"""
    ok = asyncio.run(_qr_login_and_save(env_file, timeout_seconds=timeout))
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
