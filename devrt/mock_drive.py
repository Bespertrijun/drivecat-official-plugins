"""
Plugin Dev Runtime — Mock Drive。

内存中的虚拟文件系统，方法签名对齐宿主 drives.base.BaseDrive（阶段 1）：
list_files / list_files_page / search_files / get_ancestors / rename / move / delete / mkdir /
ensure_dir / get_quota。改名、移动、删除都真正作用在内存里，使预览和执行结果一致。
"""

import asyncio
import itertools
import time
from typing import List, Optional

from devrt.stubs import FileInfo, ListDetailResult, ListResult


class DriveListLimitError(RuntimeError):
    """与宿主 DriveListLimitError 同名：供插件按类名识别平铺上限短路。"""


# ── 默认文件列表 ──

DEFAULT_FILES = [
    # 根目录下的文件夹
    FileInfo(id="d1", name="动漫", size=0, is_dir=True, parent_id="0"),
    FileInfo(id="d2", name="电影", size=0, is_dir=True, parent_id="0"),

    # 动漫目录下的文件
    FileInfo(id="f1", name="[BDMV] 灼眼的夏娜 S01E01.mkv", size=1_500_000_000, is_dir=False, parent_id="d1"),
    FileInfo(id="f2", name="[BDMV] 灼眼的夏娜 S01E02.mkv", size=1_400_000_000, is_dir=False, parent_id="d1"),
    FileInfo(id="f3", name="[BDMV] 灼眼的夏娜 S01E03.mkv", size=1_350_000_000, is_dir=False, parent_id="d1"),
    FileInfo(id="f4", name="[SubGroup] 进击的巨人 EP01 [1080p].mp4", size=800_000_000, is_dir=False, parent_id="d1"),
    FileInfo(id="f5", name="[SubGroup] 进击的巨人 EP02 [1080p].mp4", size=750_000_000, is_dir=False, parent_id="d1"),
    FileInfo(id="f6", name="[SubGroup] 进击的巨人 EP03 [1080p].mp4", size=780_000_000, is_dir=False, parent_id="d1"),

    # 电影目录下的文件
    FileInfo(id="f7", name="星际穿越.2014.BluRay.1080p.mkv", size=4_200_000_000, is_dir=False, parent_id="d2"),
    FileInfo(id="f8", name="盗梦空间.2010.BluRay.1080p.mkv", size=3_800_000_000, is_dir=False, parent_id="d2"),
    FileInfo(id="f9", name="千与千寻.2001.BluRay.1080p.mkv", size=2_100_000_000, is_dir=False, parent_id="d2"),

    # 根目录下的零散文件
    FileInfo(id="f10", name="README.txt", size=1024, is_dir=False, parent_id="0"),
    FileInfo(id="f11", name="notes.md", size=2048, is_dir=False, parent_id="0"),
]

_ORDER_KEYS = {
    "name": lambda f: f.name.lower(),
    "size": lambda f: f.size or 0,
    "modified_at": lambda f: f.modified_at or 0,
}


def _copy(f: FileInfo, **overrides) -> FileInfo:
    data = dict(
        id=f.id, name=f.name, size=f.size, is_dir=f.is_dir, parent_id=f.parent_id,
        modified_time=f.modified_time, content_hash=f.content_hash, download_id=f.download_id,
        location=f.location,
    )
    data.update(overrides)
    return FileInfo(**data)


class MockDrive:
    """
    内存虚拟文件系统。

    rename / move / delete 后内存中真正生效。返回给调用方的 FileInfo 是副本，改它不影响网盘。
    """

    def __init__(
        self,
        files: Optional[List[FileInfo]] = None,
        quota: Optional[dict] = None,
    ):
        # 深拷贝默认列表，防止跨测试污染
        source = files if files is not None else DEFAULT_FILES
        base = time.time() - 86400
        self._files = [
            _copy(f, modified_time=f.modified_time if f.modified_time is not None else base + i * 60)
            for i, f in enumerate(source)
        ]
        # 默认 15 TB 总量，已用 ~30%。可按 drive_config_id 在 server 里自定义。
        self._quota = quota or {"used": 4_500_000_000_000, "total": 15_000_000_000_000}
        self._seq = itertools.count(1)
        self._dir_lock = asyncio.Lock()

    # ── 内部 ──

    def _get(self, file_id: str) -> Optional[FileInfo]:
        return next((f for f in self._files if f.id == file_id), None)

    def _children(self, parent_id: str) -> List[FileInfo]:
        return [f for f in self._files if f.parent_id == parent_id]

    def _new_id(self, prefix: str) -> str:
        while True:
            candidate = f"{prefix}{next(self._seq)}"
            if self._get(candidate) is None:
                return candidate

    @staticmethod
    def _check_name(name: str) -> None:
        if not isinstance(name, str) or not name.strip() or "/" in name or "\x00" in name or name in (".", ".."):
            raise ValueError(f"非法的目录名: {name!r}")

    # ── drive.list ──

    async def get_quota(self) -> dict:
        """返回 `{used, total}` 配额快照。"""
        return dict(self._quota)

    async def list_files(self, parent_id: str = "0") -> List[FileInfo]:
        """列出指定目录下的文件和文件夹。"""
        return [_copy(f) for f in self._children(parent_id)]

    async def list_files_detail(self, parent_id: str = "0") -> ListDetailResult:
        """列出指定目录下的文件和文件夹，并返回该目录的完整祖先链（不含根目录 0）。"""
        pid = str(parent_id).strip() if parent_id is not None else ""
        if not pid:
            raise ValueError("115 列举缺少目录 ID")
        anc = [] if pid == "0" else await self.get_ancestors(pid)
        return ListDetailResult(files=[_copy(f) for f in self._children(pid)], ancestors=anc)

    async def list_files_flat_detail(
        self, folder_id: str = "0", *, max_items: Optional[int] = None,
    ) -> ListDetailResult:
        """递归平铺列出目录及所有子孙目录下的文件，并返回该目录的完整祖先链。"""
        fid = str(folder_id).strip() if folder_id is not None else ""
        if not fid:
            raise ValueError("115 平铺列举缺少目录 ID")
        if fid != "0":
            root = self._get(fid)
            if root is None or not root.is_dir:
                raise LookupError(f"目录不存在: {fid}")
            anc = await self.get_ancestors(fid)
        else:
            anc = []
        cap = int(max_items) if max_items is not None and max_items > 0 else None
        out: List[FileInfo] = []
        queue = [fid]
        seen = {fid}
        while queue:
            cur = queue.pop(0)
            for item in self._children(cur):
                if item.is_dir:
                    if item.id not in seen:
                        seen.add(item.id)
                        queue.append(item.id)
                else:
                    out.append(_copy(item))
                    if cap is not None and len(out) > cap:
                        raise DriveListLimitError(f"平铺列举文件数超过安全上限 {cap}")
        return ListDetailResult(files=out, ancestors=anc)

    async def list_files_flat(
        self, folder_id: str = "0", *, max_items: Optional[int] = None,
    ) -> List[FileInfo]:
        """递归平铺列出目录及所有子孙目录下的文件（不含目录，保留各自直属 parent_id）。"""
        return (await self.list_files_flat_detail(folder_id, max_items=max_items)).files

    async def list_files_page(
        self,
        parent_id: str = "0",
        page_token: Optional[str] = None,
        limit: int = 100,
        order_by: str = "name",
        order_dir: str = "asc",
    ) -> ListResult:
        """分页列目录。page_token 是下一页的起始下标（字符串）；目录排在文件前面。"""
        key = _ORDER_KEYS.get(order_by, _ORDER_KEYS["name"])
        rows = sorted(self._children(parent_id), key=key, reverse=(order_dir == "desc"))
        rows.sort(key=lambda f: not f.is_dir)  # 稳定排序：目录在前，组内保持上面的顺序
        start = int(page_token) if page_token and str(page_token).isdigit() else 0
        limit = max(1, int(limit))
        page = rows[start:start + limit]
        next_token = str(start + limit) if start + limit < len(rows) else None
        return ListResult(files=[_copy(f) for f in page], next_page_token=next_token)

    async def search_files(self, keyword: str) -> List[FileInfo]:
        """全盘按文件名搜索（不区分大小写），location 为父目录名。"""
        kw = (keyword or "").lower()
        if not kw:
            return []
        result = []
        for f in self._files:
            if kw in f.name.lower():
                parent = self._get(f.parent_id) if f.parent_id not in (None, "0") else None
                result.append(_copy(f, location=parent.name if parent else "/"))
        return result

    async def get_ancestors(self, folder_id: str) -> List[dict]:
        """从根到 folder_id 的祖先链（含 folder_id 自身）：[{id, name}, ...]；根目录 "0" 返回 []。"""
        if folder_id in (None, "", "0"):
            return []
        chain = []
        current = self._get(folder_id)
        if current is None:
            raise LookupError(f"目录不存在: {folder_id}")
        seen = set()
        while current is not None and current.id not in seen:
            seen.add(current.id)
            chain.append({"id": current.id, "name": current.name})
            current = self._get(current.parent_id) if current.parent_id not in (None, "0") else None
        return list(reversed(chain))

    async def resolve_path(self, remote_path) -> Optional[str]:
        """类似 mkdir -p（与宿主一致：缺的目录会被建出来）。"""
        current = "0"
        for part in [p for p in str(remote_path).split("/") if p]:
            current = await self.ensure_dir(current, part)
        return current

    async def find_by_path(self, path: str) -> Optional[FileInfo]:
        """DevRT 辅助：按绝对路径找文件 / 目录（只读，不建目录）。"""
        current: Optional[FileInfo] = None
        parent = "0"
        for part in [p for p in str(path).split("/") if p]:
            current = next((f for f in self._children(parent) if f.name == part), None)
            if current is None:
                return None
            parent = current.id
        return _copy(current) if current is not None else None

    # ── drive.rename / drive.move / drive.delete ──

    async def rename(self, file_id: str, new_name: str) -> bool:
        """重命名文件（内存中真正改名）。"""
        f = self._get(file_id)
        if f is None:
            return False
        f.name = new_name
        f.modified_time = f.modified_at = time.time()
        return True

    async def move(self, file_id: str, new_parent_id: str) -> bool:
        """移动到新的父目录。目标不存在 / 不是目录 / 移进自己的子孙目录 → False。"""
        f = self._get(file_id)
        if f is None:
            return False
        if new_parent_id != "0":
            target = self._get(new_parent_id)
            if target is None or not target.is_dir:
                return False
            chain = {a["id"] for a in await self.get_ancestors(new_parent_id)}
            if file_id in chain:
                return False
        f.parent_id = new_parent_id
        return True

    async def delete(self, file_id: str) -> bool:
        """删除文件 / 目录（目录连同子孙一起删）。"""
        f = self._get(file_id)
        if f is None:
            return False
        doomed = {file_id}
        changed = True
        while changed:
            changed = False
            for item in self._files:
                if item.parent_id in doomed and item.id not in doomed:
                    doomed.add(item.id)
                    changed = True
        self._files = [item for item in self._files if item.id not in doomed]
        return True

    # ── drive.upload（目录部分） ──

    async def mkdir(self, parent_id: str, name: str) -> Optional[str]:
        """创建目录，返回新目录 ID（与宿主一致；同名也会再建一个）。"""
        self._check_name(name)
        new_id = self._new_id("d")
        self._files.append(FileInfo(id=new_id, name=name, size=0, is_dir=True, parent_id=parent_id,
                                    modified_time=time.time()))
        return new_id

    async def ensure_dir(self, parent_id: str, name: str) -> str:
        """幂等确保 parent_id 下存在名为 name 的目录，返回目录 ID。"""
        self._check_name(name)
        async with self._dir_lock:
            existing = next((f for f in self._children(parent_id) if f.is_dir and f.name == name), None)
            if existing is not None:
                return existing.id
            return await self.mkdir(parent_id, name)

    # ── DevRT 辅助 ──

    def get_file(self, file_id: str) -> Optional[FileInfo]:
        """按 ID 获取文件信息。"""
        return self._get(file_id)

    def to_dict_list(self, parent_id: str) -> list:
        """返回适合 JSON 序列化的文件列表。"""
        return [
            {
                "id": f.id,
                "name": f.name,
                "size": f.size,
                "is_dir": f.is_dir,
            }
            for f in self._files
            if f.parent_id == parent_id
        ]
