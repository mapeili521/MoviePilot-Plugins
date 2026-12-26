import json
import re
import os
import threading
import time
import uuid
from pathlib import Path

import requests
from apscheduler.triggers.cron import CronTrigger
from lxml import etree

from app.sdk.config import settings
from app.sdk import scheduler
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .audit import audit
from .backups import limits, location, maintain, records, ID
from .notice import Notice, MODES
from .emby import Emby, EmbyError, mapped_path
from .core import media_roots, MediaFilter, Rotation, EXT, atomic, digest, identify, placeholder, priority, scan_counts, update


class TmdbError(ValueError):
    def __init__(self, reason, stop=True):
        super().__init__(reason)
        self.stop = stop


class LocalNfoRefresh(_PluginBase):
    plugin_name = "本地 NFO 标题与简介更新"
    plugin_desc = "预览、修复或覆盖电影和分集标题与简介，定时复查缺失资料。"
    plugin_icon = "https://raw.githubusercontent.com/mapeili521/MoviePilot-Plugins/main/icons/LocalNfoRefresh.png"
    plugin_version = "0.8.0"
    plugin_author = "mapeili521"
    author_url = "https://github.com/mapeili521"
    plugin_config_prefix = "localnforefresh_"
    plugin_order = 50
    auth_level = 1

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.cfg = {}
        self.generation = 0

    def init_plugin(self, config=None):
        self.stop_service()
        self.cfg = dict(config or {})
        action = self.cfg.pop("action", "")
        backup_action = self.cfg.pop("backup_action", "")
        if backup_action in ("统计备份空间", "立即清理备份"):
            action = backup_action
        if self.cfg.pop("test_emby", False):
            action = "测试 Emby 连接"
        if action:
            self.update_config(dict(self.cfg, action="", backup_action="", test_emby=False))
            scheduler.add_plugin_once_job(type(self).__name__, "manual", self.run, "NFO 手动任务",
                                          delay_seconds=2, func_kwargs={"action": action})

    def get_state(self):
        return bool(self.cfg.get("enabled"))

    def get_service(self):
        if not self.get_state():
            return []
        trigger = CronTrigger.from_crontab(self.cfg.get("cron") or "30 4 * * *",
                                           timezone="Asia/Shanghai")
        return [dict(id="LocalNfoRefresh.daily", name="复查本地元数据", trigger=trigger,
                     func=self.run, kwargs={})]

    def stop_service(self):
        self.generation += 1
        scheduler.remove_plugin_once_job(type(self).__name__, "manual")

    def get_api(self):
        return []

    def get_command(self):
        return []

    def run(self, action="定时复查"):
        if not self.lock.acquire(blocking=False):
            logger.warning(f"[本地NFO] {action} 已跳过，上一任务仍在运行")
            return
        rows = []
        notice = Notice(action)
        started = time.monotonic()
        logger.info(f"[本地NFO] 开始 {action}")
        try:
            cfg = dict(self.cfg)
            if action in ("测试路径映射", "测试单条 Emby 刷新"):
                source = (cfg.get("test_path") or "").strip()
                if not Path(source).is_absolute() or ".." in Path(source).parts:
                    raise ValueError("请填写 MP 中的媒体文件绝对路径")
                target = mapped_path(source, cfg.get("emby_paths") or "")
                rows.extend(["MP 原路径 " + source, "Emby 查询路径 " + target])
                logger.info(f"[本地NFO] 映射测试 {source} => {target}")
                if MediaFilter(cfg).blocked(Path(source)):
                    rows.append("命中排除规则，未查询 Emby")
                else:
                    client = Emby(cfg)
                    try:
                        item_id = client.resolve(source)
                    finally:
                        rows.append("最终查询路径 " + client.target)
                    rows.append("唯一匹配 Emby ID " + item_id)
                    if action == "测试单条 Emby 刷新":
                        client.refresh(item_id)
                        rows.append("Emby 已接受刷新请求 ID=" + item_id)
                return
            if action == "测试通知":
                rows.append("测试通知 · 收到此消息说明当前渠道可达。")
                return
            if action == "重置轮询进度":
                for name in ("rotation_preview", "rotation_write", "smart_preview", "smart_write"):
                    self.save_data(name, {})
                rows.append("已重置预览和写入的全库轮询进度")
                return
            if action == "测试 TMDB 连接":
                self.lookup("movie/550", cfg)
                rows.append("TMDB 测试成功，已查询电影 550。分集匹配请使用仅预览。")
                return
            if action == "测试 Emby 连接":
                names = Emby(cfg).libraries()
                rows.append(f"Emby 连接成功，{len(names)} 个媒体库：" + "、".join(names))
                return
            if action in ("立即清理备份", "统计备份空间"):
                rows.append(self.backup_report(cfg, action == "立即清理备份"))
                notice.backup = rows[-1].split(" · ")[-1]
                return
            roots = media_roots(cfg.get("roots"))
            if action in ("预览历史缓存 NFO", "隔离已预览缓存 NFO"):
                self.cache_files(cfg, roots, rows, action.startswith("隔离"))
                return
            if action == "重试 Emby 刷新":
                self.refresh_batch(cfg, roots, rows, self.generation, notice)
            elif action == "撤销最近批次":
                self.rollback(roots, rows)
                skipped = [line for line in rows if line.startswith(("路径已变化", "跳过已变化"))]
                if skipped:
                    notice.errors.append(f"撤销时跳过 {len(skipped)} 项，请查看详情")
                rows.append(f"已撤销 {sum(line.startswith('已撤销') for line in rows)} 项")
            else:
                writing = action == "立即写入" or (action == "定时复查" and cfg.get("write"))
                if writing and cfg.get("auto_clean", True):
                    limits(cfg)
                self.scan(cfg, roots, action, rows, notice)
                if writing and cfg == self.cfg and (cfg.get("auto_clean", True) or
                        (cfg.get("notify") and cfg.get("notify_backup", True))):
                    report = self.backup_report(cfg, cfg.get("auto_clean", True))
                    notice.backup = report.split(" · ")[-1]
                    rows.insert(max(0, len(rows)-1), report)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, (EmbyError, OSError, ValueError, re.error)) else type(exc).__name__
            if isinstance(exc, requests.RequestException):
                reason = "网络请求失败"
            notice.stopped = True
            notice.errors.append(reason if isinstance(exc, (TmdbError, EmbyError)) else type(exc).__name__ + "，请查看插件详情")
            rows.append("任务中止：" + reason)
            logger.error(f"[本地NFO] {rows[-1]}")
        finally:
            try:
                self.save_data("report", rows[-300:] or ["本次没有到期条目"])
                summary = rows[-1] if rows else "无到期条目"
                logger.info(f"[本地NFO] {action} 结束，耗时 {time.monotonic()-started:.1f} 秒，{summary}")
                body = notice.render(cfg, time.monotonic()-started, summary)
                if body:
                    try:
                        self.post_message(title=self.plugin_name, text=body)
                        logger.info("[本地NFO] 通知已提交给 MP，渠道送达请查看 MP 消息记录")
                    except Exception as exc:
                        logger.warning(f"[本地NFO] 通知提交失败 {type(exc).__name__}")
                else:
                    reason = "未开启运行摘要" if not cfg.get("notify") else "不符合通知时机 " + str(cfg.get("notify_mode") or MODES[0])
                    logger.info(f"[本地NFO] 跳过通知：{reason}")
            finally:
                self.lock.release()

    def cache_files(self, cfg, roots, rows, apply):
        # Only newly created sidecars with an intact journal and identical content qualify.
        backup = self.backup_root(cfg)
        approved = self.get_data("cache_preview") or {}
        selected = {}
        if backup.is_dir():
            for folder in backup.iterdir():
                for journal in records(folder) or ():
                    if journal.suffix != ".json":
                        continue
                    rec = json.loads(journal.read_text(encoding="utf-8"))
                    path = Path(rec["path"])
                    if (rec["existed"] or path.parent.name != ".@__thumb"
                            or path.resolve() != path or not path.is_file()
                            or not any(path.is_relative_to(r) for r in roots)):
                        continue
                    if digest(path.read_bytes()) == rec["after"]:
                        selected[str(path)] = rec["after"]
        count = 0
        for name, expected in selected.items():
            path = Path(name)
            if apply:
                if approved.get(name) != expected or path.resolve() != path or digest(path.read_bytes()) != expected:
                    continue
                target = path.with_suffix(".nfo.quarantine-" + uuid.uuid4().hex)
                path.rename(target)
                rows.append("已隔离 " + str(target))
            else:
                rows.append("可隔离 " + name)
            count += 1
        self.save_data("cache_preview", {} if apply else selected)
        rows.append(("已隔离" if apply else "预览可隔离") + f" {count} 个缓存 NFO，仅含凭据完整且由插件新建的文件")

    def clean_queue(self, filters):
        queue = self.get_data("emby_queue") or {}
        kept = {k:v for k,v in queue.items() if not filters.builtin(Path(k))}
        removed = len(queue) - len(kept)
        if removed:
            self.save_data("emby_queue", kept)
            logger.info(f"[本地NFO] 已移除系统缓存刷新记录 {removed} 条")
        return kept, removed

    def scan(self, cfg, roots, action, rows, notice):
        generation = self.generation
        preview = action in ("仅预览", "强制全库预览") or (action == "定时复查" and not cfg.get("write"))
        filters = MediaFilter(cfg)
        queue, removed = ({}, 0) if action == "只读核查缺失简介" else self.clean_queue(filters)
        skipped_dirs = skipped_files = 0
        state = self.get_data("queue") or {}
        mappings = json.loads(cfg.get("mapping") or "{}")
        now = time.time()
        candidates = {}
        mode = "只读核查" if action == "只读核查缺失简介" else "仅预览" if preview else "正式写入"
        scan_errors = []
        def walk_error(exc):
            scan_errors.append(exc.filename)
            notice.errors.append(f"目录读取失败，错误码 {exc.errno}")
            logger.warning(f"[本地NFO] 无法扫描目录 {exc.filename}，错误码 {exc.errno}")

        for root in roots:
            logger.info(f"[本地NFO] {mode} 扫描目录 {root}")
            if filters.directory(root):
                skipped_dirs += 1
                continue
            for directory, dirs, files in os.walk(root, onerror=walk_error):
                size = len(dirs)
                dirs[:] = [n for n in dirs if not filters.directory(Path(directory) / n)]
                skipped_dirs += size - len(dirs)
                for name in files:
                    path = Path(directory) / name
                    if path.suffix.lower() in EXT and not path.is_symlink():
                        if filters.enabled and name.startswith("._"):
                            skipped_files += 1
                            continue
                        candidates[str(path)] = root
        days = int(cfg.get("recent") or 0)
        cycle = int(cfg.get("cycle") or 7) * 86400
        if days not in (0, 7, 15, 30) or not 86400 <= cycle <= 365 * 86400:
            raise ValueError("优先天数或复查周期不合法")
        expression = (cfg.get("pattern") or "").strip()
        pattern = re.compile(expression, re.I) if expression else None
        if action == "只读核查缺失简介":
            def emit(line):
                logger.info("[本地NFO] 简介核查 " + line)
                rows.append(line)
            counts = audit(candidates, roots, mappings, pattern,
                           lambda route, lang: self.lookup(route, cfg, raw_lang=lang),
                           emit, lambda: generation == self.generation)
            if counts["未核实"] or counts["识别失败"]:
                notice.errors.append("简介核查未全部完成，请查看插件日志")
            notice.summary = "只读简介核查，" + "，".join(f"{k} {counts[k]}" for k in
                ("三语均空", "有简介", "未核实", "识别失败")) + f"，目录错误 {len(scan_errors)}"
            emit(notice.summary)
            return
        smart = cfg.get("smart") and action == "定时复查"
        if smart:
            smart_slot = "smart_preview" if preview else "smart_write"
            state = self.get_data(smart_slot) or {}
            cycle = 30 * 86400
        pending = sorted(priority(p, state, now, days, cycle) for p in candidates)
        cache = {}
        batch = uuid.uuid4().hex
        modes = {f: cfg.get(f, "修复占位") for f in ("title", "plot")}
        eligible, planned = scan_counts(pending, action, cfg.get("limit"))
        if smart:
            eligible = sum(not row[0] for row in pending)
            planned = min(planned, eligible)
        rotation = None
        work = [entry[-1] for entry in pending[:planned]]
        if action == "强制全库预览":
            work = [entry[-1] for entry in pending]
            planned = len(work)
        elif not smart and cfg.get("rotate") and str(cfg.get("limit") or "").strip():
            slot = "rotation_preview" if preview else "rotation_write"
            rotation = Rotation(pending, self.get_data(slot) or {}, int(cfg["limit"]), bool(scan_errors))
            work = rotation.work
            planned = len(work)
        logger.info(f"[本地NFO] 发现 {len(pending)} 个文件，本轮计划 {planned}，全库轮询 {bool(rotation)}")
        changed = waiting = errors = total = matched = written = unchanged = 0
        missing_plot = missing_title = no_plot = 0
        for key in work:
            changes = {}
            unknown = False
            before = errors
            previous = state.get(key, {})
            if generation != self.generation or total >= planned:
                break
            total += 1
            delay = 86400
            label = f"[本地NFO] [{total}/{planned}] {key}"
            logger.info(f"{label} 开始识别")
            stage = "本地识别"
            try:
                path, old, root, endpoint = identify(Path(key), candidates[key], cfg.get("create"), mappings, roots[candidates[key]])
                stage = "TMDB 查询"
                logger.info(f"{label} 查询 TMDB {endpoint}")
                if endpoint not in cache:
                    cache[endpoint] = self.lookup(endpoint, cfg, pattern)
                matched += 1
                stage = "字段比较"
                logger.info(f"{label} TMDB 匹配成功 {endpoint}")
                changes = update(root, cache[endpoint], modes, pattern, cfg.get("protect"))
                unknown = any(modes[f] != "保留" and placeholder(root.findtext(f) or "", pattern) for f in modes)
                plot_gap = placeholder(root.findtext("plot") or "", pattern)
                title_gap = placeholder(root.findtext("title") or "", pattern)
                missing_plot += int(plot_gap)
                missing_title += int(title_gap)
                no_plot += int(plot_gap and not cache[endpoint].get("plot"))
                if plot_gap:
                    reason = "配置语言无有效简介" if not cache[endpoint].get("plot") else "有简介，策略未采用"
                    logger.info(f"{label} 简介待补：{reason}")
                if changes:
                    fields = "、".join({"title":"标题", "plot":"简介"}[f] for f in changes)
                    if preview:
                        logger.info(f"{label} 预览差异 {fields}，未写入")
                    elif generation != self.generation:
                        logger.warning(f"{label} 任务已停止，未写入")
                        break
                    else:
                        stage = "NFO 写入"
                        data = etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=True)
                        if cfg.get("backup", True):
                            self.backed_write(path, old, data, batch, cfg)
                        else:
                            atomic(path, data, old)
                        stage = "NFO 回读"
                        if path.read_bytes() != data:
                            raise ValueError("写入后文件内容不一致")
                        written += 1
                        notice.changes.append((key, changes))
                        logger.info(f"{label} NFO 写入成功，回读一致，更新 {fields}，文件 {path.name}")
                        stage = "Emby 入队"
                        manual_id = str(mappings.get(key, {}).get("emby_id") or "")
                        legacy = manual_id and cfg.get("emby_url") and cfg.get("emby_key")
                        if cfg.get("emby_sync") or legacy:
                            queue[key] = dict(nfo=str(path), after=digest(data), item=manual_id)
                            self.save_data("emby_queue", queue)
                    rows.append(key + " " + json.dumps(changes, ensure_ascii=False))
                    changed += 1
                else:
                    unchanged += 1
                    logger.info(f"{label} 未更新：内容一致、远端无有效内容或策略保留")
                if unknown:
                    logger.info(f"{label} 仍有空缺或占位，等待复查")
                    waiting += 1
                    delay = min(cycle, max(86400, previous.get("delay", 0) * 2))
                else:
                    delay = cycle
            except TmdbError as exc:
                logger.warning(f"{label} {exc}")
                notice.errors.append(f"{Path(key).name}：{exc}")
                rows.append(f"{key}：{exc}")
                errors += 1
                if exc.stop:
                    notice.stopped = True
                    break
            except (ValueError, TypeError, OSError, etree.XMLSyntaxError) as exc:
                errors += 1
                logger.warning(f"{label} {stage}失败：{exc}")
                reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                notice.errors.append(f"{Path(key).name}：{stage}失败 {reason[:80]}")
                rows.append(f"{key}：{stage}失败：{exc}")
            if smart:
                streak = previous.get("streak", 0) + 1 if unknown and not changes and errors == before else 0
                days_due = (7 if streak >= 7 else 3 if streak >= 3 else 1) if unknown else 30
                state[key] = dict(due=now + (0 if errors > before else days_due * 86400), streak=streak)
                if total % 25 == 0:
                    self.save_data(smart_slot, state)
            elif rotation:
                rotation.mark(key, errors > before)
                if total % 25 == 0:
                    self.save_data(slot, rotation.records)
            elif not preview or action == "定时复查":
                state[key] = dict(due=now + delay, delay=delay)
        if smart:
            self.save_data(smart_slot, {k:v for k,v in state.items() if k in candidates or scan_errors})
        elif rotation:
            self.save_data(slot, rotation.records)
        elif not preview or action == "定时复查":
            self.save_data("queue", {k:v for k,v in state.items() if k in candidates or scan_errors})
        summary = (f"{mode} 检查 {total}/{planned}，TMDB 匹配 {matched}，差异 {changed}，"
                   f"写入成功 {written}，未更新 {unchanged}，待补 {waiting}，扫描异常 {errors}，"
                   f"目录错误 {len(scan_errors)}，未处理 {planned-total}")
        if generation != self.generation:
            notice.stopped = True
        summary += f"，处理后缺标题 {missing_title}，缺简介 {missing_plot}，其中远端无有效简介 {no_plot}"
        summary += f"，跳过目录 {skipped_dirs}，过滤辅助文件 {skipped_files}，移除缓存重试 {removed}"
        if rotation:
            summary += "，" + ("可读目录范围，" if scan_errors else "") + rotation.report()
        logger.info(f"[本地NFO] {summary}")
        notice.summary = summary
        rows.append(summary)
        if not preview and queue and generation == self.generation:
            self.refresh_batch(cfg, roots, rows, generation, notice)
            rows.append(summary + "；" + rows[-1])

    def refresh_batch(self, cfg, roots, rows, generation, notice):
        filters = MediaFilter(cfg)
        queue, removed = self.clean_queue(filters)
        if removed:
            rows.append(f"已移除系统缓存刷新记录 {removed} 条")
        if not queue:
            rows.append("没有待刷新的 Emby 条目")
            return
        client = Emby(cfg)
        mappings = json.loads(cfg.get("mapping") or "{}")
        submitted = set()
        failed = cancelled = processed = 0
        for key, task in list(queue.items()):
            if generation != self.generation or processed >= 100:
                break
            if task.get("tries", 0) >= 3 and notice.action != "重试 Emby 刷新":
                continue
            if filters.blocked(Path(key)):
                continue
            if not cfg.get("emby_sync") and not (task["item"] and cfg.get("emby_url") and cfg.get("emby_key")):
                continue
            path = Path(task["nfo"])
            try:
                if not any(path.resolve().is_relative_to(root) for root in roots):
                    continue
                processed += 1
                if path.is_symlink() or not path.is_file() or digest(path.read_bytes()) != task["after"]:
                    cancelled += 1
                    why = "符号链接" if path.is_symlink() else "文件缺失" if not path.is_file() else "NFO 摘要变化"
                    rows.append(f"已取消过期刷新 {why}：{key}")
                    logger.info("[本地NFO] " + rows[-1])
                else:
                    item = str(mappings.get(key, {}).get("emby_id") or "") or client.resolve(key)
                    if generation != self.generation:
                        break
                    if item not in submitted:
                        client.refresh(item)
                        submitted.add(item)
                    logger.info(f"[本地NFO] Emby 已接受刷新请求 ID={item} {key}")
                    rows.append(f"Emby 已接受刷新请求 {item}：{key}")
                del queue[key]
            except (EmbyError, OSError) as exc:
                failed += 1
                task["tries"] = task.get("tries", 0) + 1
                status = "暂停自动重试" if task["tries"] >= 3 else "下批重试"
                msg = f"Emby {status} 第{task['tries']}次 {Path(key).name}：{exc if isinstance(exc, EmbyError) else '文件访问失败'}"
                logger.warning(f"[本地NFO] {msg} {key} => {getattr(client,'target',key)}")
                rows.append(msg)
                notice.errors.append(msg)
                queue[key] = queue.pop(key)
                if str(exc).startswith(("Emby HTTP 401", "Emby HTTP 403", "Emby HTTP 429", "Emby 网络连接失败")):
                    break
            finally:
                self.save_data("emby_queue", queue)
        notice.emby = f"Emby 已提交 {len(submitted)} 项，失败 {failed}，取消 {cancelled}，队列剩余 {len(queue)}，暂停 {sum(t.get('tries', 0)>=3 for t in queue.values())}"
        rows.append(notice.emby)

    def lookup(self, endpoint, cfg, pattern=None, raw_lang=None):
        generation = self.generation
        for wait in (5, 15, 30, None):
            try:
                return self._lookup(endpoint, cfg, pattern, raw_lang)
            except TmdbError as exc:
                if not wait or not re.search(r"代理连接失败|TLS|超时|连接异常|HTTP 5[0-9]{2}", str(exc)):
                    raise
                logger.warning(f"[本地NFO] {exc}，{wait} 秒后重试 {endpoint}")
                time.sleep(wait)
                if generation != self.generation:
                    raise TmdbError("配置变化，停止重试") from None

    def _lookup(self, endpoint, cfg, pattern, raw_lang):
        custom = (cfg.get("token") or "").strip()
        token = custom or getattr(settings, "TMDB_API_KEY", "")
        if hasattr(token, "get_secret_value"):
            token = token.get_secret_value()
        token = re.sub(r"^Bearer\s+", "", (token or "").strip(), flags=re.I)
        if not token:
            raise TmdbError("缺少 TMDB 凭据")
        domain = (getattr(settings, "TMDB_API_DOMAIN", "") or "api.themoviedb.org").strip().rstrip("/")
        domain = domain.removeprefix("https://").removesuffix("/3")
        if not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", domain):
            raise TmdbError("请检查 MP 的 TMDB API 域名格式")
        proxies = getattr(settings, "PROXY", None)
        source = "插件" if custom else "MP"
        route = "已配置" if proxies else "未配置"
        logger.info(f"[本地NFO] TMDB {domain}，MP 代理{route}，凭据来源 {source}")
        result = {"title": "", "plot": ""}
        for lang in ([raw_lang] if raw_lang else dict.fromkeys(["zh-CN", cfg.get("fallback") or "zh-CN"])):
            params = {"language": lang}
            headers = {}
            if len(token) == 32:
                params["api_key"] = token
            else:
                headers["Authorization"] = "Bearer " + token
            try:
                resp = requests.get(f"https://{domain}/3/{endpoint}", params=params,
                                    headers=headers, timeout=(5, 15), proxies=proxies,
                                    allow_redirects=False)
            except requests.exceptions.ProxyError:
                raise TmdbError("TMDB 代理连接失败") from None
            except requests.exceptions.SSLError:
                raise TmdbError("TMDB TLS 证书或握手失败") from None
            except requests.Timeout:
                raise TmdbError("TMDB 请求超时") from None
            except requests.RequestException as exc:
                raise TmdbError(f"TMDB 连接异常 {type(exc).__name__}") from None
            code = resp.status_code
            if code != 200:
                reason = {401:"凭据无效", 403:"访问被拒绝", 404:"条目不存在，请核对 ID 和季集号",
                          429:"请求过于频繁"}.get(code, "接口响应异常")
                raise TmdbError(f"TMDB HTTP {code} {reason}", stop=code != 404)
            try:
                obj = resp.json()
            except ValueError:
                raise TmdbError("TMDB 返回非 JSON 内容，请检查 API 域名和代理") from None
            if not isinstance(obj, dict) or not obj.get("id"):
                raise TmdbError("TMDB 响应缺少条目 ID")
            if raw_lang:
                return obj
            for f, val in (("title", obj.get("name") or obj.get("title")), ("plot", obj.get("overview"))):
                if not result[f] and val and not placeholder(val, pattern):
                    result[f] = val
            if all(result.values()):
                break
        return result

    def backup_root(self, cfg):
        return location(self.get_data_path(), cfg.get("backup_dir") or "", type(self).__name__)

    def backup_report(self, cfg, clean):
        root = self.backup_root(cfg)
        return f"{root} · " + maintain(root, cfg, self.get_data("last_batch"), clean)

    def backed_write(self, path, old, data, batch, cfg):
        directory = self.backup_root(cfg) / batch
        if directory.is_symlink():
            raise ValueError("备份批次目录异常")
        directory.mkdir(parents=True, exist_ok=True)
        key = uuid.uuid4().hex
        if old is not None:
            (directory / (key + ".bak")).write_bytes(old)
        journal = dict(path=str(path), after=digest(data), existed=old is not None)
        (directory / (key + ".json")).write_text(json.dumps(journal), encoding="utf-8")
        try:
            atomic(path, data, old)
        except Exception:
            (directory / (key + ".json")).unlink(missing_ok=True)
            (directory / (key + ".bak")).unlink(missing_ok=True)
            raise
        self.save_data("last_batch", batch)
        self.save_data("last_location", {"batch": batch, "root": str(directory.parent)})

    def rollback(self, roots, rows):
        batch = self.get_data("last_batch")
        if not batch:
            rows.append("没有可撤销的批次")
            return
        saved = self.get_data("last_location") or {}
        root = Path(self.get_data_path()) / "backups"
        if saved.get("batch") == batch:
            root = Path(saved["root"])
        if not ID.fullmatch(batch) or root.is_symlink() or not records(root / batch):
            raise ValueError("最近批次不完整或目录不可用，已停止撤销")
        directory = root / batch
        for journal in directory.glob("*.json"):
            item = json.loads(journal.read_text())
            path = Path(item["path"])
            if path.is_symlink() or not any(path.resolve().is_relative_to(r) for r in roots):
                rows.append("路径已变化：" + str(path))
                continue
            current = path.read_bytes() if path.is_file() else None
            if current is None or digest(current) != item["after"]:
                rows.append("跳过已变化文件：" + str(path))
                continue
            if item["existed"]:
                atomic(path, journal.with_suffix(".bak").read_bytes(), current)
            else:
                path.unlink()
            journal.unlink()
            journal.with_suffix(".bak").unlink(missing_ok=True)
            rows.append("已撤销：" + str(path))

        if not any(directory.iterdir()):
            directory.rmdir()
            self.save_data("last_batch", "")

    def get_page(self):
        return [{"component":"pre", "props":{"style":"white-space:pre-wrap;overflow-wrap:anywhere"},
                 "text":"\n".join(self.get_data("report") or ["尚无运行记录"])}]

    def get_form(self):
        modes = ["修复占位", "只补空缺", "跟随覆盖", "仅中文覆盖", "优先中文", "保留"]
        fields = [
            ("enabled",f"启用定时任务 · 插件 v{self.plugin_version}","VSwitch",{}), ("write","允许定时写入","VSwitch",{}),
            ("roots","刮削路径（每行一个，可加 #电影 或 #电视剧）","VTextarea",{}),
            ("filter_system","过滤 NAS 系统目录及 macOS 辅助文件","VSwitch",{}),
            ("filter_extra","过滤 sample、extras、trailers 目录","VSwitch",{}),
            ("exclude_dirs","额外排除目录（目录名或绝对路径，每行一个）","VTextarea",{}),
            ("title","标题策略","VSelect",{"items":modes}), ("plot","简介策略","VSelect",{"items":modes}),
            ("protect","保护较长的已有简介","VSwitch",{}),
            ("recent","优先检查最近修改的媒体（天，0 关闭）","VSelect",{"items":[0,7,15,30]}),
            ("smart","智能定时复查（优先于轮询，按到期时间检查）","VSwitch",{}),
            ("rotate","全库轮询（填写每轮数量后生效，忽略复查间隔）","VSwitch",{}),
            ("cycle","完整条目复查间隔（1–365 天）","VTextField",{}),
            ("pattern","额外占位正则（完整匹配，多个用 | 分隔）","VTextField",{}),
            ("cron","北京时间 Cron","VTextField",{}), ("limit","每轮最多检查文件数（留空每轮全库，含未到期文件）","VTextField",{}),
            ("create","允许为可靠匹配创建 NFO","VSwitch",{}),
            ("token","TMDB 凭据（可留空以读取宿主 API Key）","VTextField",{"type":"password"}),
            ("fallback","可选回退语言，如 en-US","VTextField",{}),
            ("mapping","手动映射 JSON，以媒体文件完整路径为键，值含 id、可选 season 和 episode","VTextarea",{}),
            ("emby_sync","自动刷新 Emby（仅写入有变化的条目后）","VSwitch",{}),
            ("auto_paths","自动识别 Emby 路径（手动映射优先）","VSwitch",{}),
            ("emby_name","MP 中的 Emby 服务器名称（只有一台可留空）","VTextField",{}),
            ("emby_paths","路径映射，每行 /MP目录 => /Emby目录，路径相同可留空","VTextarea",{}),
            ("test_path","测试映射用的 MP 媒体文件完整路径","VTextField",{}),
            ("test_emby","保存后测试 Emby 连接（结果见详情，优先执行）","VSwitch",{}),
            ("emby_url","可选 Emby API 地址（含 /emby）","VTextField",{}),
            ("emby_key","可选 Emby API Key，地址和密钥均留空时读取 MP","VTextField",{"type":"password"}),
            ("backup_action","备份管理（保存后执行一次，优先于常规操作）","VSelect",
             {"items":["","统计备份空间","立即清理备份"]}),
            ("backup","写入前备份 NFO（关闭后新写入无法撤销）","VSwitch",{}),
            ("backup_dir","备份父目录（容器内路径，空白使用默认位置）","VTextField",{}),
            ("auto_clean","正式写入任务结束后清理旧备份，保护最近批次","VSwitch",{}),
            ("keep_days","保留天数","VTextField",{"type":"number","min":1}),
            ("keep_batches","最多保留批次","VTextField",{"type":"number","min":1}),
            ("keep_mb","备份容量上限（MiB）","VTextField",{"type":"number","min":1}),
            ("notify","通过 MP 发送运行摘要","VSwitch",{}),
            ("preview_notice","预览也发送摘要（需开启运行摘要，忽略通知时机）","VSwitch",{}),
            ("notify_mode","通知时机","VSelect",{"items":MODES}),
            ("notify_details","显示更新文件明细","VSwitch",{}),
            ("notify_limit","更新明细上限（1–30）","VTextField",{"type":"number","min":1,"max":30}),
            ("notify_compare","显示标题修改前后对比","VSwitch",{}),
            ("notify_emby","摘要显示 Emby 刷新结果","VSwitch",{}),
            ("notify_backup","摘要显示备份占用和清理结果","VSwitch",{}),
            ("action","保存后执行一次","VSelect",{"items":["","仅预览","只读核查缺失简介","预览历史缓存 NFO","隔离已预览缓存 NFO","强制全库预览","立即写入","测试单条 Emby 刷新","测试通知","测试路径映射","重置轮询进度","测试 TMDB 连接","重试 Emby 刷新","撤销最近批次"]})]
        controls = {name: {"component":comp,"props":dict(props, model=name, label=label)}
                    for name,label,comp,props in fields}
        def group(keys):
            return [controls.pop(key) for key in keys.split()]
        nodes = group("enabled write action cron limit smart rotate title plot roots exclude_dirs emby_sync auto_paths notify")
        panels = []
        for title, keys in [
            ("识别、过滤与 TMDB", "filter_system filter_extra protect recent cycle pattern create token fallback mapping"),
            ("Emby 连接与路径测试", "emby_name emby_paths test_path test_emby emby_url emby_key"),
            ("备份与清理", "backup backup_action backup_dir auto_clean keep_days keep_batches keep_mb"),
            ("通知详情", "preview_notice notify_mode notify_details notify_limit notify_compare notify_emby notify_backup")]:
            panels.append({"component":"VExpansionPanel", "content":[
                {"component":"VExpansionPanelTitle","text":title},
                {"component":"VExpansionPanelText","props":{"eager":True},"content":group(keys)}]})
        nodes.append({"component":"VExpansionPanels","content":panels})
        nodes.extend(controls.values())
        return [{"component":"VForm","content":nodes}], dict(smart=False, auto_paths=True, filter_system=True, filter_extra=True, exclude_dirs="", test_path="", backup_action="", backup=True, auto_clean=True, backup_dir="", keep_days=7, keep_batches=10, keep_mb=500,
                emby_sync=False, test_emby=False, enabled=False, write=False, title=modes[0],
                plot=modes[0], cron="30 4 * * *", limit="", rotate=False, recent=0, cycle=7, protect=False, pattern="", create=False, notify=False,
                preview_notice=True, notify_mode=MODES[0], notify_details=True, notify_limit=10, notify_compare=True,
                notify_emby=True, notify_backup=True)
