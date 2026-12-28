"""AstrBot 群打卡插件

每天在设定时间自动为指定 QQ 群「群打卡」（OneBot send_group_sign），
失败自动重试，成功后可选在群里发通知。
"""

import asyncio
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register

PLUGIN_NAME = "astrbot_plugin_group_sign"
TZ = ZoneInfo("Asia/Shanghai")


@register(
    PLUGIN_NAME,
    "huzhi",
    "每天定时在指定 QQ 群自动群打卡（群签到），失败自动重试，成功后群里通知",
    "1.0.0",
)
class GroupSignPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_dir = str(StarTools.get_data_dir(PLUGIN_NAME))
        self.state_file = os.path.join(self.data_dir, "state.json")
        self.state = self._load_state()
        self.scheduler: AsyncIOScheduler | None = None

    # ---------------- 状态 ----------------

    def _load_state(self) -> dict:
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_state(self) -> None:
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"[群打卡] 保存状态失败: {e}")

    # ---------------- 配置 ----------------

    def _groups(self) -> list[int]:
        out: list[int] = []
        for g in self.config.get("groups") or []:
            s = str(g).strip()
            if s.isdigit() and int(s) not in out:
                out.append(int(s))
        return out

    def _parse_time(self) -> tuple[int, int]:
        t = str(self.config.get("sign_time") or "00:00").strip()
        try:
            hh, mm = t.split(":")
            h, m = int(hh), int(mm)
            if 0 <= h <= 23 and 0 <= m <= 59:
                return h, m
        except Exception:
            pass
        logger.warning(f"[群打卡] sign_time 格式无效: {t!r}，使用 00:00")
        return 0, 0

    # ---------------- 平台 ----------------

    def _platforms(self) -> list[tuple[str, object]]:
        """返回 [(platform_id, client), ...]，只取 aiocqhttp(OneBot) 平台。"""
        res: list[tuple[str, object]] = []
        try:
            insts = self.context.platform_manager.platform_insts
        except Exception:
            insts = []
        for p in insts:
            try:
                meta = p.meta()
                if getattr(meta, "name", "") != "aiocqhttp":
                    continue
                client = p.get_client() if hasattr(p, "get_client") else getattr(p, "bot", None)
                if client is not None:
                    res.append((meta.id, client))
            except Exception as e:
                logger.debug(f"[群打卡] 检查平台失败: {e}")
        return res

    # ---------------- 打卡 ----------------

    async def _sign_once(self, group_id: int) -> tuple[bool, str]:
        plats = self._platforms()
        if not plats:
            return False, "没有可用的 aiocqhttp(OneBot) 平台连接"
        err = ""
        for _pid, client in plats:
            try:
                await client.call_action("send_group_sign", group_id=group_id)
                return True, ""
            except Exception as e:
                err = str(e)
        return False, err or "未知错误"

    async def _sign_with_retry(self, group_id: int) -> tuple[bool, str]:
        retries = max(0, int(self.config.get("retry_count", 3) or 0))
        interval = max(1, int(self.config.get("retry_interval", 30) or 30))
        err = ""
        for attempt in range(retries + 1):
            ok, err = await self._sign_once(group_id)
            if ok:
                return True, ""
            if attempt < retries:
                logger.warning(
                    f"[群打卡] 群 {group_id} 第 {attempt + 1} 次失败: {err}，{interval}s 后重试"
                )
                await asyncio.sleep(interval)
        return False, err

    async def _notify(self, group_id: int, text: str) -> None:
        plats = self._platforms()
        for pid, _client in plats:
            session = f"{pid}:GroupMessage:{group_id}"
            try:
                ok = await self.context.send_message(session, MessageChain().message(text))
                if ok:
                    return
            except Exception as e:
                logger.debug(f"[群打卡] send_message 失败: {e}")
        for _pid, client in plats:
            try:
                await client.call_action("send_group_msg", group_id=group_id, message=text)
                return
            except Exception as e:
                logger.debug(f"[群打卡] send_group_msg 失败: {e}")
        logger.warning(f"[群打卡] 群 {group_id} 通知发送失败")

    async def _run(self, reason: str, force: bool = False) -> dict:
        groups = self._groups()
        if not groups:
            logger.info("[群打卡] 未配置群号，跳过")
            return {}
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        signed = self.state.setdefault("signed", {})
        tpl = str(self.config.get("notify_template") or "✅ 今日群打卡完成（{date}）")
        results: dict[int, dict] = {}
        for gid in groups:
            if not force and signed.get(str(gid)) == today:
                logger.info(f"[群打卡] 群 {gid} 今日已打卡，跳过")
                results[gid] = {"ok": True, "skipped": True}
                continue
            ok, err = await self._sign_with_retry(gid)
            if ok:
                signed[str(gid)] = today
                results[gid] = {"ok": True}
                logger.info(f"[群打卡] 群 {gid} 打卡成功（{reason}）")
                if self.config.get("notify_success", True):
                    await self._notify(gid, tpl.replace("{date}", today))
            else:
                results[gid] = {"ok": False, "error": err}
                logger.error(f"[群打卡] 群 {gid} 打卡失败（{reason}）: {err}")
            self._save_state()
        self.state["last_run"] = datetime.now(TZ).isoformat(timespec="seconds")
        self.state["last_reason"] = reason
        self._save_state()
        return results

    # ---------------- 调度 ----------------

    async def _daily_job(self) -> None:
        try:
            await self._run("定时")
        except Exception as e:
            logger.error(f"[群打卡] 定时任务异常: {e}")

    async def _catch_up(self) -> None:
        try:
            await asyncio.sleep(15)  # 等平台连接就绪
            h, m = self._parse_time()
            now = datetime.now(TZ)
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now < target:
                return
            today = now.strftime("%Y-%m-%d")
            signed = self.state.get("signed", {})
            pending = [g for g in self._groups() if signed.get(str(g)) != today]
            if pending:
                logger.info(f"[群打卡] 今日尚未打卡，启动补打: {pending}")
                await self._run("启动补打")
        except Exception as e:
            logger.error(f"[群打卡] 补打异常: {e}")

    async def initialize(self) -> None:
        if not self.config.get("enabled", True):
            logger.info("[群打卡] 配置为关闭状态（enabled=false），不启动定时任务")
            return
        h, m = self._parse_time()
        try:
            self.scheduler = AsyncIOScheduler(timezone=TZ)
            self.scheduler.add_job(
                self._daily_job,
                CronTrigger(hour=h, minute=m, timezone=TZ),
                id="group_sign_daily",
                replace_existing=True,
                misfire_grace_time=3600,
                coalesce=True,
            )
            self.scheduler.start()
            logger.info(
                f"[群打卡] 已启动，每天 {h:02d}:{m:02d} 打卡，共 {len(self._groups())} 个群"
            )
        except Exception as e:
            logger.error(f"[群打卡] 调度器启动失败: {e}")
        if self.config.get("catch_up", False):
            asyncio.create_task(self._catch_up())

    async def terminate(self) -> None:
        try:
            if self.scheduler:
                self.scheduler.shutdown(wait=False)
        except Exception:
            pass

    # ---------------- 指令 ----------------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("群打卡")
    async def cmd_sign(self, event: AstrMessageEvent):
        """立即执行一次群打卡"""
        groups = self._groups()
        if not groups:
            yield event.plain_result(
                "还没配置群号：WebUI → 插件 → 群打卡 → 配置 →「要打卡的群号列表」里添加。"
            )
            return
        results = await self._run("手动", force=True)
        lines = ["群打卡结果："]
        for gid, r in results.items():
            if r.get("ok"):
                lines.append(f"  {gid} ✅ 成功")
            else:
                lines.append(f"  {gid} ❌ 失败：{r.get('error', '未知')}")
        yield event.plain_result("\n".join(lines))

    @filter.command("打卡状态")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看群打卡配置与状态"""
        h, m = self._parse_time()
        groups = self._groups()
        signed = self.state.get("signed", {})
        lines = [
            f"群打卡：{'开启' if self.config.get('enabled', True) else '关闭'}",
            f"打卡时间：{h:02d}:{m:02d}（每天）",
            f"群号：{', '.join(str(g) for g in groups) if groups else '（未配置）'}",
            f"上次执行：{self.state.get('last_run') or '无'}（{self.state.get('last_reason') or '-'}）",
        ]
        for gid in groups:
            lines.append(f"  {gid}：{signed.get(str(gid), '未打卡')}")
        yield event.plain_result("\n".join(lines))
