#!/usr/bin/env python3
"""
微信收藏链接批量导出工具（Windows版）
======================================

适用于微信 4.1.8.67，自动从微信PC端收藏夹中逐条导出链接。

核心方案：
  使用 ctypes 调用 Windows API (mouse_event) 发送滚轮事件滚动列表。
  逐条单击打开 → 点击...菜单 → 键盘导航复制链接 → 点击X关闭。
  通过链接去重判断是否到了新条目。

使用前准备：
  pip install pyautogui pyperclip pillow

使用步骤：
  1. 校准：python wechat_fav_exporter.py --calibrate
  2. 测试：python wechat_fav_exporter.py --test
  3. 导出：python wechat_fav_exporter.py --run
  4. 续传：python wechat_fav_exporter.py --run --resume

安全退出：
  - 将鼠标快速移到屏幕左上角(0,0) → 紧急停止
  - 按 Ctrl+C → 安全中断，进度自动保存
"""

import json
import os
import sys
import time
import ctypes
import logging
from datetime import datetime
from pathlib import Path

try:
    import pyautogui
    import pyperclip
except ImportError:
    print("=" * 50)
    print("缺少依赖库，请先运行以下命令安装：")
    print()
    print("  pip install pyautogui pyperclip pillow")
    print("=" * 50)
    sys.exit(1)

# ============================================================
# 全局配置
# ============================================================

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.15

WORK_DIR = Path(__file__).parent
CONFIG_FILE = WORK_DIR / "fav_exporter_config.json"
OUTPUT_FILE = WORK_DIR / "exported_links.txt"
PROGRESS_FILE = WORK_DIR / "export_progress.json"
LOG_FILE = WORK_DIR / "export_log.txt"

# Windows API 常量
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120

DEFAULT_CONFIG = {
    "description": "微信收藏导出工具配置（由 --calibrate 生成）",

    # ---- 收藏列表区域 ----
    "fav_item_pos":    {"x": 400, "y": 200, "desc": "收藏条目的点击位置"},
    "fav_list_area":   {"x": 400, "y": 400, "desc": "收藏列表的滚动区域"},

    # ---- 文章窗口区域 ----
    "article_menu_btn":   {"x": 950, "y": 50,  "desc": "文章窗口的「...」菜单按钮"},
    "article_close_btn":  {"x": 1000, "y": 10, "desc": "文章窗口的关闭(X)按钮"},
    "copy_link_from_bottom": 7,   # 「复制链接」在菜单中从底部数第几项（用↑键导航）


    # ---- 时间参数（秒）----
    "wait_article_open":  1.0,
    "wait_menu_popup":    0.5,
    "wait_after_copy":    0.3,
    "wait_after_close":   0.5,
    "wait_after_scroll":  0.3,
    "key_interval":       0.03,  # ↑键每次间隔

    # ---- ctypes 滚动参数 ----
    "scroll_per_tick": 3,          # 每次滚一条需要几个 tick（校准时确定）
    "scroll_tick_interval": 0.05,  # 每个 tick 之间的间隔（秒）

    # ---- 运行参数 ----
    "max_items":          0,
    "max_consecutive_dup": 10,     # 滚动模式下，连续多少次重复/空后切换到下移模式
    "max_move_down":      5,       # 下移模式最多尝试几次
    "item_height_px":     127,     # 每条条目的像素高度（用于下移模式）
}


# ============================================================
# 日志
# ============================================================

def setup_logging():
    logger = logging.getLogger("wechat_fav")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S')
    fh = logging.FileHandler(LOG_FILE, encoding='utf-8')
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger

logger = setup_logging()


# ============================================================
# 配置管理
# ============================================================

def load_config() -> dict:
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            saved = json.load(f)
        config = DEFAULT_CONFIG.copy()
        config.update(saved)
        return config
    return DEFAULT_CONFIG.copy()

def save_config(config: dict):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    logger.info(f"配置已保存到 {CONFIG_FILE}")

def load_progress() -> dict:
    if PROGRESS_FILE.exists():
        with open(PROGRESS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {"processed": 0, "links": [], "last_link": "", "last_time": None}

def save_progress(progress: dict):
    progress["last_time"] = datetime.now().isoformat()
    with open(PROGRESS_FILE, 'w', encoding='utf-8') as f:
        json.dump(progress, f, ensure_ascii=False, indent=2)


# ============================================================
# 剪贴板
# ============================================================

_SENTINEL = "__WECHAT_FAV_EMPTY__"

def clear_clipboard():
    try:
        pyperclip.copy(_SENTINEL)
    except Exception:
        pass

def get_clipboard() -> str:
    try:
        text = pyperclip.paste().strip()
        if text == _SENTINEL:
            return ""
        return text
    except Exception:
        return ""

def is_valid_link(text: str) -> bool:
    return bool(text) and (text.startswith("http://") or text.startswith("https://"))

def is_wechat_article(url: str) -> bool:
    """判断是否为微信公众号文章链接"""
    return "mp.weixin.qq.com" in url


# ============================================================
# ctypes 滚动
# ============================================================

def ctypes_scroll_tick(n=1):
    """
    执行 n 个滚轮 tick（每个 tick = 一个 WHEEL_DELTA）。
    n > 0 向下滚动（查看更多内容），n < 0 向上。
    """
    user32 = ctypes.windll.user32
    for _ in range(abs(n)):
        delta = -WHEEL_DELTA if n > 0 else WHEEL_DELTA
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)
        time.sleep(0.05)


def scroll_one_item(config: dict):
    """
    滚动大约一个条目的高度。
    先将鼠标移到列表区域，然后发送 scroll_per_tick 个滚轮事件。
    """
    x = config["fav_list_area"]["x"]
    y = config["fav_list_area"]["y"]
    ticks = config.get("scroll_per_tick", 3)
    interval = config.get("scroll_tick_interval", 0.05)

    pyautogui.moveTo(x, y)
    time.sleep(0.1)

    user32 = ctypes.windll.user32
    for _ in range(ticks):
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, -WHEEL_DELTA, 0)
        time.sleep(interval)

    time.sleep(config.get("wait_after_scroll", 0.4))


# ============================================================
# UI 操作
# ============================================================

def click_pos(config: dict, key: str):
    """点击配置中指定的坐标"""
    x = config[key]["x"]
    y = config[key]["y"]
    pyautogui.click(x, y)

def safe_close_article(config: dict):
    """安全关闭文章窗口（点击窗口右上角X按钮）"""
    click_pos(config, "article_close_btn")
    time.sleep(0.2)
    # 补点一次，防止第一次点到了内部弹窗的关闭而非窗口关闭
    click_pos(config, "article_close_btn")
    time.sleep(0.2)




# ============================================================
# 校准工具
# ============================================================

DEFAULT_COUNTDOWN = 4

def countdown_capture(seconds: int = DEFAULT_COUNTDOWN) -> tuple:
    """倒计时后自动记录鼠标坐标"""
    for i in range(seconds, 0, -1):
        print(f"\r    {i} 秒后自动记录鼠标位置，请将鼠标移到目标上... ", end="", flush=True)
        time.sleep(1)
    x, y = pyautogui.position()
    print(f"\r    >>> 已记录坐标: ({x}, {y})                              ")
    return x, y

def countdown_action(seconds: int, message: str):
    """倒计时后执行操作"""
    for i in range(seconds, 0, -1):
        print(f"\r    {i} 秒后{message} ", end="", flush=True)
        time.sleep(1)
    print(f"\r    >>> 执行中...                                          ")


def calibrate():
    """交互式校准流程"""
    print()
    print("=" * 60)
    print("  微信收藏导出工具 - 校准模式（适用于微信 4.1.8.67）")
    print("=" * 60)
    print()
    print("  请先打开微信，从左侧列表进入「收藏」，再点击左侧分类的「链接」。")
    print()
    print("  所有坐标记录都采用【倒计时自动捕获】方式：")
    print("  您按 Enter 后会有几秒倒计时，")
    print("  在此期间将鼠标移到目标位置，保持不动即可。")
    print()
    input("  准备好后按 Enter 开始校准...")

    config = load_config()

    # ---- 步骤1：条目位置 ----
    print("\n" + "-" * 50)
    print("  步骤 1/6：标记收藏条目的点击位置")
    print("  脚本运行时会反复单击这个位置来打开文章。")
    print("  请将鼠标移到当前列表第一条的中心位置。")
    input("  按 Enter 开始倒计时...")
    x, y = countdown_capture(4)
    config["fav_item_pos"] = {"x": x, "y": y, "desc": "收藏条目的点击位置"}

    # ---- 步骤2：列表滚动区域 ----
    print("\n" + "-" * 50)
    print("  步骤 2/6：标记收藏列表的滚动区域")
    print("  脚本滚动列表时会把鼠标移到这个位置。")
    print("  请将鼠标移到列表左侧边缘的空白区域（避免指向任何条目）。")
    input("  按 Enter 开始倒计时...")
    x, y = countdown_capture(4)
    config["fav_list_area"] = {"x": x, "y": y, "desc": "收藏列表的滚动区域"}

    # ---- 步骤3：打开一篇文章，记录「...」菜单按钮 ----
    print("\n" + "-" * 50)
    print("  步骤 3/6：标记文章窗口的「...」菜单按钮")
    print()
    print("  请按以下顺序操作：")
    print("  1) 切到微信，单击打开一篇文章")
    print("  2) 把弹出的窗口调整到合适大小，挪到主窗口上方，")
    print("     使右上角的按钮正好落在空白区域上")
    print("  3) 回到命令行按 Enter 启动倒计时")
    print("  4) 倒计时期间切回微信，将鼠标移到文章窗口右上角「...」按钮上")
    input("  按 Enter 开始倒计时...")
    x, y = countdown_capture(4)
    config["article_menu_btn"] = {"x": x, "y": y, "desc": "文章窗口的「...」菜单按钮"}

    # ---- 步骤4：记录关闭按钮 ----
    print("\n" + "-" * 50)
    print("  步骤 4/6：标记文章窗口的关闭(X)按钮")
    print("  文章窗口仍然打开着，请将鼠标移到右上角的关闭(X)按钮上，不需要点击。")
    input("  按 Enter 开始倒计时...")
    x, y = countdown_capture(4)
    config["article_close_btn"] = {"x": x, "y": y, "desc": "文章窗口的关闭(X)按钮"}

    # ---- 步骤5：确认「复制链接」在菜单中的位置 ----
    print("\n" + "-" * 50)
    print("  步骤 5/6：确认「复制链接」在菜单中的位置")
    print()
    print("  脚本现在会自动点击「...」弹出菜单，请切到微信观察。")
    input("  按 Enter 开始倒计时...")
    countdown_action(3, "点击「...」菜单...")
    click_pos(config, "article_menu_btn")
    time.sleep(0.5)
    print()
    print("  请数一下「复制链接」是从下往上数第几项。")
    print(f"  当前设置：倒数第 {config.get('copy_link_from_bottom', 7)} 项")
    print()
    choice = input("  直接回车确认，或输入新的数字: ").strip()
    if choice:
        try:
            config["copy_link_from_bottom"] = int(choice)
        except ValueError:
            print("  输入无效，保持默认值")
    print(f"  >>> 「复制链接」= 倒数第 {config.get('copy_link_from_bottom', 7)} 项")

    # 自动关闭菜单和文章窗口
    print("\n  正在自动关闭菜单和文章窗口...")
    pyautogui.press('escape')  # 关闭菜单
    time.sleep(0.3)
    safe_close_article(config)  # 关闭文章窗口
    time.sleep(0.3)
    print("  >>> 已关闭")

    # ---- 步骤6：校准滚动精度（可选） ----
    print("\n" + "-" * 50)
    print("  步骤 6/6（可选）：校准滚轮滚动精度")
    print()
    print("  接下来测试滚动一条需要几个滚轮 tick。")
    print("  每次按 Enter 后倒计时 3 秒，届时请观察微信收藏列表的滚动效果。")
    print()

    ticks = config.get("scroll_per_tick", 3)

    while True:
        print(f"\n  当前设置: {ticks} 个 tick")
        input("  按 Enter 开始倒计时...")

        countdown_action(3, "执行滚动...")

        # 移动鼠标到列表区域并滚动
        lx = config["fav_list_area"]["x"]
        ly = config["fav_list_area"]["y"]
        pyautogui.moveTo(lx, ly)
        time.sleep(0.2)

        user32 = ctypes.windll.user32
        for _ in range(ticks):
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, -WHEEL_DELTA, 0)
            time.sleep(0.05)

        time.sleep(0.5)

        print("  滚动已执行！请回到命令行回答：")
        print("  1 - 刚好一条 / 略少于一条（推荐，不会遗漏）")
        print("  2 - 滚动太多了")
        print("  3 - 滚动太少了")
        print("  4 - 手动输入 tick 数")
        choice = input("  请选择 (1/2/3/4): ").strip()

        if choice == "1":
            config["scroll_per_tick"] = ticks
            print(f"  >>> 已设定: {ticks} tick/条")
            break
        elif choice == "2":
            ticks = max(1, ticks - 1)
        elif choice == "3":
            ticks += 1
        elif choice == "4":
            try:
                ticks = int(input("  请输入 tick 数: "))
                ticks = max(1, ticks)
            except ValueError:
                print("  输入无效")
        else:
            print("  输入无效")

    # 保存配置
    save_config(config)

    # 汇总
    print("\n" + "=" * 60)
    print("  校准完成！配置汇总：")
    print("=" * 60)
    for key in ['fav_item_pos', 'fav_list_area', 'article_menu_btn', 'article_close_btn']:
        val = config[key]
        print(f"  {val['desc']:35s}  ({val['x']}, {val['y']})")
    print(f"  {'「复制链接」菜单位置':35s}  倒数第 {config.get('copy_link_from_bottom', 7)} 项")
    print(f"  {'滚动精度':35s}  {config['scroll_per_tick']} tick/条")
    print(f"\n  配置文件: {CONFIG_FILE}")
    print()
    print("  下一步：")
    print(f"    python {Path(__file__).name} --test    # 测试模式（默认处理 5 条）")
    print(f"    python {Path(__file__).name} --run     # 批量导出")
    print("=" * 60)


# ============================================================
# 核心：单击打开条目并获取链接
# ============================================================

def click_and_get_link(config: dict, y_offset: int = 0) -> str:
    """
    单击 fav_item_pos 打开条目，然后通过菜单复制链接。
    
    y_offset: 在 fav_item_pos 基础上向下偏移的像素数（用于最后一页下移模式）
    
    返回：
      - 公众号文章：短链接
      - 外部链接：从文章窗口获取的链接
      - 点击失败：空字符串
    """
    clear_clipboard()
    
    # 单击打开条目（支持Y轴偏移）
    x = config["fav_item_pos"]["x"]
    y = config["fav_item_pos"]["y"] + y_offset
    pyautogui.click(x, y)
    time.sleep(config["wait_article_open"])
    
    # 点击"..."菜单
    click_pos(config, "article_menu_btn")
    time.sleep(config["wait_menu_popup"])
    
    # 用键盘导航到「复制链接」
    copy_link_pos = config.get("copy_link_from_bottom", 7)
    key_interval = config.get("key_interval", 0.03)
    for _ in range(copy_link_pos):
        pyautogui.press('up')
        time.sleep(key_interval)
    pyautogui.press('enter')
    time.sleep(config["wait_after_copy"])
    
    link = get_clipboard()
    
    # 无论是否获取到链接，都尝试关闭文章窗口
    # （使用点击 X 按钮的方式，子窗口不覆盖主窗口，所以即使没打开窗口也不会误触）
    safe_close_article(config)
    time.sleep(config["wait_after_close"])
    
    return link if is_valid_link(link) else ""


def run_export(resume: bool = False):
    """主导出流程"""
    config = load_config()

    if not CONFIG_FILE.exists():
        print("错误：未找到配置文件，请先运行校准：")
        print(f"  python {Path(__file__).name} --calibrate")
        return

    # 加载或初始化进度
    if resume:
        progress = load_progress()
        processed = progress["processed"]
        links = list(progress.get("links", []))
        links_set = set(links)
        last_link = progress.get("last_link", "")
        logger.info(f"断点续传：已有 {processed} 条记录，{len(links)} 条唯一链接")
    else:
        progress = {"processed": 0, "links": [], "last_link": ""}
        processed = 0
        links = []
        links_set = set()
        last_link = ""
        with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
            f.write(f"# 微信收藏链接导出 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"# 每行一条链接\n\n")

    max_dup = config.get("max_consecutive_dup", 20)

    print("=" * 60)
    print("  微信收藏链接批量导出")
    print("=" * 60)
    print()
    print(f"  滚动方式: ctypes mouse_event ({config.get('scroll_per_tick', 3)} tick/条)")
    print()
    print("  工作流程：")
    print("  1. 单击打开条目 → 点击...菜单 → 键盘导航复制链接 → 关闭")
    print("  2. 检查链接是否已存在（去重）")
    print("  3. 滚动到下一条，重复")
    print("  （如果点击到空白处，不会打开任何窗口，自动补滚重试）")
    print()
    print("注意事项：")
    print("  - 运行期间请不要操作鼠标和键盘")
    print("  - 鼠标移到屏幕左上角(0,0) → 紧急停止")
    print("  - Ctrl+C → 安全中断，进度自动保存")
    print()

    if resume and last_link:
        print(f"断点续传：上次停在的链接为:")
        print(f"  {last_link[:80]}...")
        print()
        print("请确保微信收藏列表已手动滚动到上次停止的位置附近。")
        print("（脚本会从当前可见的条目开始，通过去重跳过已导出的链接）")
        print()

    # 前置询问：拓取多少条
    target_input = input("请输入本次要成功拓取的条数（直接回车 = 不限制）：").strip()
    if target_input:
        try:
            max_items = int(target_input)
            print(f"\n  → 目标：成功拓取 {max_items} 条后停止")
        except ValueError:
            print("  输入无效，将不限制数量")
            max_items = 0
    else:
        max_items = 0
        print("\n  → 不限制数量，直到全部处理完成")
    print()

    # 倒计时
    countdown = 5
    print(f"{countdown} 秒后开始，请确保微信收藏列表已打开且可见...")
    for i in range(countdown, 0, -1):
        print(f"  {i}...")
        time.sleep(1)
    print("开始！\n")

    # 统计
    new_count = 0
    dup_count = 0
    fail_count = 0
    wechat_count = 0
    external_count = 0
    consecutive_dup = 0
    
    # 下移模式状态
    move_down_mode = False
    move_down_count = 0
    max_move_down = config.get("max_move_down", 5)
    # 一条条目的大致像素高度：用屏幕高度 / 14条 估算，或用固定值80px
    item_height_px = config.get("item_height_px", 80)

    try:
        while True:
            # 检查最大数量
            if max_items > 0 and new_count >= max_items:
                logger.info(f"已成功拓取 {max_items} 条，停止")
                break

            # 检查是否应该切换到下移模式
            if not move_down_mode and consecutive_dup >= max_dup:
                logger.info(f"连续 {max_dup} 次未获取到新链接，切换到下移模式")
                move_down_mode = True
                move_down_count = 0
                consecutive_dup = 0  # 重置计数器

            # 下移模式下，检查是否已达到最大下移次数
            if move_down_mode and move_down_count >= max_move_down:
                logger.info(f"下移模式已尝试 {max_move_down} 次，到达列表末尾，自动停止")
                break

            processed += 1

            # 计算当前的Y轴偏移
            if move_down_mode:
                y_offset = (move_down_count + 1) * item_height_px
                logger.info(f"[{processed}] 下移模式（第{move_down_count + 1}次，偏移 {y_offset}px）")
            else:
                y_offset = 0

            # 核心操作：单击打开 → 菜单复制链接 → 关闭
            logger.info(f"[{processed}] 尝试打开条目...")
            link = click_and_get_link(config, y_offset=y_offset)

            if not link:
                logger.info(f"[{processed}] 未获取到链接")
                fail_count += 1
                consecutive_dup += 1
                if move_down_mode:
                    move_down_count += 1
                else:
                    scroll_one_item(config)
                continue

            if link in links_set:
                logger.info(f"[{processed}] [重复跳过] {link[:60]}...")
                dup_count += 1
                consecutive_dup += 1
                if move_down_mode:
                    move_down_count += 1
                else:
                    scroll_one_item(config)
                continue

            # 新链接，保存它
            consecutive_dup = 0
            links.append(link)
            links_set.add(link)
            new_count += 1

            with open(OUTPUT_FILE, 'a', encoding='utf-8') as f:
                f.write(link + '\n')

            if is_wechat_article(link):
                wechat_count += 1
                logger.info(f"  [公众号] {link}")
            else:
                external_count += 1
                logger.info(f"  [外部链接] {link[:80]}")

            # 保存进度
            last_link = link
            progress["processed"] = processed
            progress["links"] = links
            progress["last_link"] = last_link
            save_progress(progress)

            # 下移模式下拿到新链接，继续下移
            if move_down_mode:
                move_down_count += 1
            else:
                scroll_one_item(config)

            # 每处理30条暂停一下
            if new_count > 0 and new_count % 30 == 0:
                logger.info(
                    f"--- 进度: 新增 {new_count} | 公众号 {wechat_count} | "
                    f"外部 {external_count} | 跳过 {dup_count} | "
                    f"失败 {fail_count} | 暂停3秒 ---"
                )
                time.sleep(3)

    except KeyboardInterrupt:
        logger.info("\n用户中断（Ctrl+C），正在保存进度...")
    except pyautogui.FailSafeException:
        logger.info("\n安全退出（鼠标移到左上角），正在保存进度...")
    except Exception as e:
        logger.error(f"\n发生异常: {e}，正在保存进度...")
        import traceback
        traceback.print_exc()
    finally:
        progress["processed"] = processed
        progress["links"] = links
        progress["last_link"] = last_link
        save_progress(progress)

        with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
            f.write(f"# 微信收藏链接导出\n")
            f.write(f"# 导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"# 共 {len(links)} 条唯一链接\n\n")
            for link in links:
                f.write(link + '\n')

        print("\n" + "=" * 60)
        print(f"  导出结束！")
        print(f"  本次处理: {processed} 条")
        print(f"  新增链接: {new_count} 条")
        print(f"    公众号文章(短链接): {wechat_count} 条")
        print(f"    外部链接: {external_count} 条")
        print(f"  重复跳过: {dup_count} 条")
        print(f"  获取失败: {fail_count} 条")
        print(f"  ----")
        print(f"  结果文件: {OUTPUT_FILE}")
        print(f"  进度文件: {PROGRESS_FILE}")
        print(f"  日志文件: {LOG_FILE}")
        print("=" * 60)
        print()
        print("  ❗ 请您务必记住最后一条的标题，以便下次从这条开始。")
        print()


# ============================================================
# 测试模式
# ============================================================

def test_single(test_count: int = 5):
    """测试模式：默认处理 5 条，验证全流程"""
    config = load_config()

    if not CONFIG_FILE.exists():
        print("错误：未找到配置文件，请先运行校准 (--calibrate)")
        return

    print("=" * 60)
    print(f"  测试模式（默认处理 {test_count} 条）")
    print("=" * 60)
    print()
    print("将测试以下流程：")
    print(f"  循环 {test_count} 次：单击打开条目 → 点击...菜单 → 复制链接 → 关闭 → 滚动")
    print()
    print("请确保微信收藏列表已打开且可见。")
    print()

    countdown = 5
    print(f"{countdown} 秒后开始...")
    for i in range(countdown, 0, -1):
        print(f"  {i}...")
        time.sleep(1)
    print("开始！\n")

    success_count = 0
    fail_count = 0
    collected_links = []

    for idx in range(1, test_count + 1):
        print(f"--- [{idx}/{test_count}] 单击打开条目并获取链接 ---")
        link = click_and_get_link(config)
        if link:
            success_count += 1
            collected_links.append(link)
            link_type = "公众号文章" if is_wechat_article(link) else "外部链接"
            print(f"  ✓ [{link_type}] {link}")
        else:
            fail_count += 1
            print(f"  ✗ 未获取到链接（可能点到空白处或非链接类型）")

        # 滚动到下一条（最后一条不需要滚动）
        if idx < test_count:
            scroll_one_item(config)

    print("\n" + "=" * 60)
    print(f"  测试完成！")
    print(f"  成功: {success_count} 条 | 失败: {fail_count} 条")
    if collected_links:
        print(f"\n  获取到的链接：")
        for i, lnk in enumerate(collected_links, 1):
            print(f"    {i}. {lnk}")
    print()
    if success_count > 0:
        print(f"  如果以上结果正确，可以开始批量导出：")
        print(f"    python {Path(__file__).name} --run")
    else:
        print(f"  所有条目均失败，请检查校准配置是否正确")
    print("=" * 60)


def show_position():
    """实时显示鼠标坐标"""
    print("实时鼠标位置追踪（按 Ctrl+C 退出）：\n")
    try:
        while True:
            x, y = pyautogui.position()
            print(f"\r  鼠标坐标: ({x:5d}, {y:5d})  ", end="", flush=True)
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n\n退出。")


def show_config():
    """显示当前配置"""
    config = load_config()
    print("=" * 60)
    print("  当前配置")
    print("=" * 60)
    for key, val in config.items():
        if isinstance(val, dict) and "x" in val:
            print(f"  {key:25s}  ({val['x']:5d}, {val['y']:5d})  {val.get('desc', '')}")
        else:
            print(f"  {key:25s}  {val}")
    print(f"\n配置文件: {CONFIG_FILE}")


# ============================================================
# 入口
# ============================================================

def print_usage():
    name = Path(__file__).name
    print(f"""
{'='*60}
  微信收藏链接批量导出工具
{'='*60}

用法：
  python {name} --calibrate       校准模式（首次使用必须先校准）
  python {name} --test            测试模式（默认处理 5 条，验证全流程）
  python {name} --run             开始批量导出
  python {name} --run --resume    断点续传
  python {name} --position        实时显示鼠标坐标
  python {name} --config          显示当前配置

工作原理：
  1. 单击打开条目 → 点击...菜单 → 键盘导航复制链接 → 点击X关闭
  2. 检查链接是否已存在（去重）
  3. ctypes 滚轮滚动到下一条
  4. 重复以上步骤

安全机制：
  - 鼠标移到屏幕左上角 (0,0) → 紧急停止
  - Ctrl+C → 安全中断，进度自动保存
  - 连续10次重复/空 → 切换下移模式，最多下移5次后停止
""")


if __name__ == "__main__":
    args = sys.argv[1:]

    if not args:
        print_usage()
    elif "--calibrate" in args:
        calibrate()
    elif "--test" in args:
        test_single()
    elif "--run" in args:
        resume = "--resume" in args
        run_export(resume=resume)
    elif "--position" in args:
        show_position()
    elif "--config" in args:
        show_config()
    else:
        print_usage()
