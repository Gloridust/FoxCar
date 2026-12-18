"""Command line: ``python -m foxcar_agent "去找红色的杯子" [--car URL] [--mock] [--max-steps N] [--voice FILE]``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from dataclasses import replace
from pathlib import Path

from .annotate import annotate_frame
from .asr import AudioError, transcribe
from .car import CarClient, CarError
from .config import (
    AgentConfig,
    ConfigError,
    config_from_env,
    default_env_file,
    load_env,
    normalize_car_url,
)
from .llm import DeepSeekClient, LLMError
from .mission import Mission, MissionResult
from .prompts import arrows_text, banner_lines

EXIT_OK = 0
EXIT_MISSION_FAILED = 1
EXIT_USAGE = 2
EXIT_CANCELLED = 130


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m foxcar_agent",
        description="FoxCar DeepSeek 意图层：用一句话指挥小车。",
    )
    p.add_argument("instruction", nargs="?", help="自然语言指令，例如：去找红色的杯子")
    p.add_argument("--car", help="小车地址，例如 http://192.168.1.50:8080（默认读 .env 的 FOXCAR_HOST）")
    p.add_argument("--mock", action="store_true", help="离线模式：本机假小车 + 假模型，不需要 API key 和小车")
    p.add_argument("--max-steps", type=int, metavar="N", help="最多调用模型的次数（默认 20）")
    p.add_argument("--voice", type=Path, metavar="FILE", help="语音指令：16 位 PCM WAV 或 Ogg Opus，≤120 秒，≤8 MiB")
    p.add_argument("--max-distance", type=float, metavar="M", help="整个任务最多行驶多少米（默认 8）")
    p.add_argument("--timeout", type=float, metavar="S", help="任务总时限，秒（默认 300）")
    p.add_argument("--max-cost", type=float, metavar="USD", help="费用上限，按高价估算（默认 0.5 美元）")
    p.add_argument("--arrows", type=int, choices=range(5, 10), metavar="N", help="候选箭头数量 5–9（默认 7）")
    p.add_argument("--hfov", type=float, metavar="DEG", help="摄像头水平视场角（度）")
    p.add_argument("--pitch", type=float, metavar="DEG", help="摄像头下倾角（度，向下为正）")
    p.add_argument("--cam-height", type=float, metavar="M", help="摄像头离地高度（米）")
    p.add_argument("--detail", choices=["low", "high"], help="每步自动画面的清晰度（默认 low）")
    p.add_argument("--image-in", choices=["tool", "user"], help="新画面放在工具结果里还是单独的用户消息里（默认 tool）")
    p.add_argument("--keep-images", type=int, metavar="K", help="上下文里保留最近几张画面（默认 2）")
    p.add_argument("--thinking", choices=["enabled", "disabled"], help="显式开关思考模式（默认不传，用 API 默认值）")
    p.add_argument(
        "--snapshot",
        type=Path,
        metavar="FILE",
        help="只取一帧画面画上箭头后保存，不调用模型、不动车（用于标定相机参数）",
    )
    p.add_argument("--log-dir", type=Path, metavar="DIR", help="运行记录目录（默认 agent/runs）")
    p.add_argument("--no-log", action="store_true", help="不保存运行记录")
    p.add_argument("--env-file", type=Path, metavar="FILE", help="配置文件（默认仓库根目录的 .env）")
    p.add_argument("--mock-time-scale", type=float, default=0.2, metavar="X", help=argparse.SUPPRESS)
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    return p


def build_config(args: argparse.Namespace) -> AgentConfig:
    if args.mock:
        if args.car:
            raise ConfigError("--mock 不能和 --car 一起用：离线模式只连本机假小车")
        env: dict[str, str] = {}  # never read .env (or the key) in mock mode
    else:
        env = load_env(args.env_file or default_env_file())
    cfg = config_from_env(env)
    lim = cfg.limits
    cfg.limits = replace(
        lim,
        max_steps=args.max_steps if args.max_steps is not None else lim.max_steps,
        max_total_distance_m=args.max_distance if args.max_distance is not None else lim.max_total_distance_m,
        mission_timeout_s=args.timeout if args.timeout is not None else lim.mission_timeout_s,
        max_cost_usd=args.max_cost if args.max_cost is not None else lim.max_cost_usd,
    )
    cam = cfg.camera
    cfg.camera = replace(
        cam,
        hfov_deg=args.hfov if args.hfov is not None else cam.hfov_deg,
        pitch_deg=args.pitch if args.pitch is not None else cam.pitch_deg,
        height_m=args.cam_height if args.cam_height is not None else cam.height_m,
    )
    if args.arrows is not None:
        cfg.arrows = replace(cfg.arrows, count=args.arrows)
    if args.detail:
        cfg.image_detail = args.detail
    if args.image_in:
        cfg.image_in = args.image_in
    if args.keep_images is not None:
        cfg.keep_images = args.keep_images
    if args.thinking:
        cfg.thinking = args.thinking
    if args.no_log:
        cfg.log_dir = None
    elif args.log_dir is not None:
        cfg.log_dir = args.log_dir
    if args.car:
        cfg.car_url = normalize_car_url(args.car)
    cfg.validate()
    if not args.mock:
        if not cfg.api_key and args.snapshot is None:
            raise ConfigError("没有 DEEPSEEK_API_KEY：复制 .env.example 为 .env 并填写，或者用 --mock 离线运行")
        if not cfg.car_url:
            raise ConfigError("没有小车地址：用 --car 指定，或在 .env 里填写 FOXCAR_HOST")
    return cfg


def print_result(result: MissionResult | None) -> None:
    if result is None:
        return
    u = result.usage
    print(
        f"\n结果：{result.outcome}（{result.summary}）\n"
        f"步数 {result.steps}，行驶 {result.distance_m:.2f} 米，用时 {result.duration_s:.1f} 秒，"
        f"停车指令{'已发送' if result.stop_sent else '未发送'}\n"
        f"模型调用 {u['calls']} 次，输入 {u['prompt_tokens']:,} token（缓存命中 {u['cache_hit_tokens']:,}），"
        f"输出 {u['completion_tokens']:,} token（推理 {u['reasoning_tokens']:,}）\n"
        f"费用约 ${u['usd_low']:.4f}–${u['usd_high']:.4f}（非高峰 ${u['usd_low_off_peak']:.4f}–${u['usd_high_off_peak']:.4f}）",
        flush=True,
    )
    if result.run_dir:
        print(f"运行记录：{result.run_dir}", flush=True)


async def run_snapshot(args: argparse.Namespace, cfg: AgentConfig) -> int:
    """Read-only: GET /snapshot.jpg and /api/status, annotate, save. No WebSocket, no skills."""
    async with contextlib.AsyncExitStack() as stack:
        if args.mock:
            from .mock.demo import MockEnvironment

            env = await stack.enter_async_context(MockEnvironment(cfg, time_scale=args.mock_time_scale))
            env.apply(cfg)
        assert cfg.car_url is not None
        car = CarClient(cfg.car_url)
        stack.push_async_callback(car.close)
        try:
            jpeg = await car.snapshot()
            telemetry = await car.status()
        except CarError as exc:
            print(f"取图失败：{exc}", file=sys.stderr)
            return EXIT_MISSION_FAILED
    lim = cfg.limits
    banner = banner_lines(
        obs_no=0, next_step=0, max_steps=lim.max_steps, elapsed_s=0.0, distance_m=0.0,
        max_distance_m=lim.max_total_distance_m, telemetry=telemetry, last_short="snapshot",
    )
    tof = telemetry.get("tof_mm")
    frame = annotate_frame(
        jpeg, cfg.camera, cfg.arrows, banner,
        tof_mm=float(tof) if isinstance(tof, (int, float)) and not isinstance(tof, bool) else None,
        out_width=cfg.image_width,
    )
    args.snapshot.write_bytes(frame.jpeg)
    cam = cfg.camera
    print(f"已保存 {args.snapshot}（原图 {len(jpeg)} 字节，hfov={cam.hfov_deg:g}° pitch={cam.pitch_deg:g}° 高度={cam.height_m:g} m）")
    print(f"候选方向：{arrows_text(frame.arrows)}")
    return EXIT_OK


async def run_cli(args: argparse.Namespace, cfg: AgentConfig) -> int:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    if task is not None:
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signal.SIGTERM, task.cancel)

    async with contextlib.AsyncExitStack() as stack:
        if args.mock:
            from .mock.demo import MockEnvironment

            env = await stack.enter_async_context(MockEnvironment(cfg, time_scale=args.mock_time_scale))
            env.apply(cfg)
            print(f"[离线模式] 假小车 {env.car_url}，假模型 {env.llm_url}", flush=True)

        instruction = args.instruction
        if args.voice is not None:
            try:
                instruction = await transcribe(args.voice, api_key=cfg.api_key, base_url=cfg.base_url)
            except AudioError as exc:
                print(f"语音文件不可用：{exc}", file=sys.stderr)
                return EXIT_USAGE
            except LLMError as exc:
                print(f"语音识别失败：{exc}", file=sys.stderr)
                return EXIT_MISSION_FAILED
            print(f"[语音识别] {instruction}", flush=True)

        llm = DeepSeekClient(
            cfg.api_key,
            cfg.base_url,
            cfg.model,
            thinking=cfg.thinking,
            max_tokens=cfg.max_tokens,
            timeout_s=cfg.limits.llm_timeout_s,
        )
        stack.push_async_callback(llm.close)
        assert cfg.car_url is not None
        car = CarClient(cfg.car_url)
        stack.push_async_callback(car.close)
        mission = Mission(cfg, car, llm, report=lambda line: print(line, flush=True))
        print(f"[任务] {instruction}", flush=True)
        try:
            result = await mission.run(instruction)
        except asyncio.CancelledError:
            # Ctrl-C / SIGTERM: the mission already sent stop in its finally block.
            if task is not None:
                task.uncancel()  # the cancel is handled; let the cleanup awaits run normally
            print_result(mission.result)
            return EXIT_CANCELLED
        print_result(result)
        return EXIT_OK if result.success else EXIT_MISSION_FAILED


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.instruction and args.voice:
        parser.error("指令文字和 --voice 只能二选一")
    if not args.instruction and not args.voice and args.snapshot is None:
        parser.error("需要一句指令，或者用 --voice 给一段语音")
    try:
        cfg = build_config(args)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        if args.snapshot is not None:
            return asyncio.run(run_snapshot(args, cfg))
        return asyncio.run(run_cli(args, cfg))
    except KeyboardInterrupt:
        return EXIT_CANCELLED


if __name__ == "__main__":
    sys.exit(main())
