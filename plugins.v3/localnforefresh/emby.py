"""Emby item lookup and scoped refresh. Never log URLs or credentials."""
from pathlib import PurePosixPath
from urllib.parse import urlsplit


class EmbyError(Exception):
    pass


def mapped_path(path, rules):
    matches = {}
    for line in rules.splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("=>")]
        if len(parts) != 2 or any(not p.startswith("/") or ".." in PurePosixPath(p).parts for p in parts):
            raise EmbyError("路径映射格式应为 /MP路径 => /Emby路径")
        src, dest = map(PurePosixPath, parts)
        if src in matches and matches[src] != dest:
            raise EmbyError("同一来源目录存在多条映射")
        matches[src] = dest
    media = PurePosixPath(path)
    for src in sorted(matches, key=lambda p: len(p.parts), reverse=True):
        if media.is_relative_to(src):
            return str(matches[src] / media.relative_to(src))
    return str(media)


def server_config(cfg):
    host = (cfg.get("emby_url") or "").strip()
    key = (cfg.get("emby_key") or "").strip()
    if not host and not key:
        try:
            from app.sdk.services import MediaServerHelper
            servers = MediaServerHelper().get_configs(include_disabled=False).values()
            name = (cfg.get("emby_name") or "").strip()
            choices = [s for s in servers if (s.type or "").lower() == "emby"
                       and s.enabled and (not name or name == s.name)]
        except Exception:
            raise EmbyError("读取 MP 媒体服务器失败，请手动填写地址和密钥") from None
        if len(choices) != 1:
            raise EmbyError("请指定唯一的已启用 MP Emby 服务器名称")
        config = choices[0].config or {}
        host, key = config.get("host"), config.get("apikey")
    if not host or not key:
        raise EmbyError("请同时填写 Emby 地址和密钥，或同时留空")
    host = host.rstrip("/")
    if "://" not in host:
        host = "http://" + host
    parsed = urlsplit(host)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
        raise EmbyError("Emby 地址格式无效")
    return (host if host.lower().endswith("/emby") else host + "/emby"), key


class Emby:
    def __init__(self, cfg, request=None):
        if request is None:
            import requests
            request = requests.request
        self.request = request
        self.url, self.key = server_config(cfg)
        self.rules = cfg.get("emby_paths") or ""
        mapped_path("/", self.rules)

    def call(self, method, route, **params):
        try:
            response = self.request(method, self.url + route, params=params,
                                    headers={"X-Emby-Token": self.key},
                                    timeout=(5, 15), allow_redirects=False)
        except Exception:
            raise EmbyError("Emby 网络连接失败") from None
        if not 200 <= response.status_code < 300:
            raise EmbyError(f"Emby HTTP {response.status_code}")
        if method == "GET":
            try:
                return response.json()
            except ValueError:
                raise EmbyError("Emby 响应格式错误") from None

    def libraries(self):
        data = self.call("GET", "/Library/VirtualFolders")
        if not isinstance(data, list):
            raise EmbyError("无法读取媒体库列表")
        return [item.get("Name", "") for item in data]

    def resolve(self, path):
        target = mapped_path(path, self.rules)
        data = self.call("GET", "/Items", Path=target, Fields="Path",
                         Recursive="true", IncludeItemTypes="Movie,Episode", Limit=2)
        if not isinstance(data, dict) or not isinstance(data.get("Items"), list):
            raise EmbyError("Emby 条目响应格式异常")
        items = data["Items"]
        count = data.get("TotalRecordCount", len(items))
        if not items:
            raise EmbyError("匹配 0 项，请检查路径映射、入库状态及可见权限")
        if len(items) != 1 or count != 1:
            raise EmbyError(f"返回 {len(items)} 项，总数 {count}，请检查重复入库或路径过滤")
        if items[0].get("Path") != target:
            raise EmbyError("返回 1 项但完整路径不一致或缺少 Path，请核对映射")
        item_id = str(items[0].get("Id", ""))
        if not item_id.isdecimal():
            raise EmbyError("条目 ID 无效")
        return item_id

    def refresh(self, item_id):
        if not item_id.isdecimal():
            raise EmbyError("条目 ID 无效")
        self.call("POST", f"/Items/{item_id}/Refresh", Recursive="false",
                  MetadataRefreshMode="Default", ImageRefreshMode="None",
                  ReplaceAllMetadata="false", ReplaceAllImages="false")
