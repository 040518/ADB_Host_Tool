"""Independent Windows / SSH / ADB endpoints and copy routes (no Qt)."""
from __future__ import annotations

import os
import posixpath
import shutil
import stat
import uuid
from dataclasses import dataclass, field

from core import adb_backend as ab


@dataclass(frozen=True)
class FileEndpoint:
    kind: str
    remote: object = None
    adb: object = None
    serial: str = ""

    @property
    def identity(self):
        return self.kind, id(self.remote), self.serial

    def require(self):
        if self.kind == "ssh" and self.remote is None:
            raise RuntimeError("请先连接 SSH 目标")
        if self.kind == "adb" and not self.serial:
            raise RuntimeError("请先选择可用的 ADB 设备；Windows 与 SSH 传输无需 ADB")

    def join(self, directory, name):
        return (os.path.join if self.kind == "windows" else posixpath.join)(directory, name)

    def command(self, command, timeout=120):
        self.require()
        if self.kind == "ssh":
            rc, out = self.remote.exec(command, timeout=timeout)
        elif self.remote is not None:
            rc, out = self.remote.adb(["-s", self.serial, "shell", command], timeout=timeout)
        else:
            rc, out = self.adb.run(["shell", command], serial=self.serial, timeout=timeout)
        if rc:
            raise RuntimeError((out or "远端操作失败").strip())
        return out

    def adb_copy(self, direction, source, destination):
        self.require()
        args = ["-s", self.serial, direction, source, destination]
        if self.remote is not None:
            rc, out = self.remote.adb(args, timeout=1800)
        else:
            rc, out = self.adb.run(args, timeout=1800, serial=None)
        if rc:
            raise RuntimeError((out or "ADB 传输失败").strip())

    def exists(self, path):
        self.require()
        if self.kind == "windows":
            return os.path.lexists(path)
        out = self.command("if [ -e %s ] || [ -L %s ]; then echo EXISTS; fi" %
                           (ab.quote(path), ab.quote(path)), timeout=30)
        return "EXISTS" in out.split()

    def mkdir(self, path):
        self.require()
        if self.kind == "windows":
            os.makedirs(path, exist_ok=True)
        else:
            self.command("mkdir -p %s" % ab.quote(path))

    def rename(self, old, new):
        if self.exists(new):
            raise FileExistsError("目标已存在：%s" % new)
        if self.kind == "windows":
            os.rename(old, new)
        else:
            self.command("mv %s %s" % (ab.quote(old), ab.quote(new)))

    def move_no_replace(self, source, target):
        if self.exists(target):
            raise FileExistsError("目标已存在：%s" % target)
        if self.kind == "windows":
            os.rename(source, target)
        elif (self.kind == "ssh" and getattr(self.remote, "backend", "") == "paramiko"
              and self.remote.client is not None):
            with self.remote.client.open_sftp() as sftp:
                sftp.rename(source, target)
        else:
            result = self.command(
                "mv -nT {source} {target} && "
                "[ ! -e {source} ] && [ ! -L {source} ] && "
                "{{ [ -e {target} ] || [ -L {target} ]; }} && echo MUXO_MOVED".format(
                    source=ab.quote(source), target=ab.quote(target)), timeout=60)
            if "MUXO_MOVED" not in result.splitlines():
                raise RuntimeError("无法移动到目标：%s" % target)

    def delete(self, paths):
        self.require()
        for path in paths:
            if not path or path in ("/", "\\"):
                raise ValueError("不能删除文件系统根目录")
            if self.kind == "windows":
                resolved = os.path.abspath(path)
                if os.path.dirname(resolved) == resolved:
                    raise ValueError("不能删除磁盘根目录")
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            else:
                self.command("rm -rf %s" % ab.quote(path))

    def read_bytes(self, path, limit=2 * 1024 * 1024):
        self.require()
        if self.kind == "windows":
            with open(path, "rb") as f:
                return f.read(limit)
        if self.kind == "ssh":
            ok, text = self.remote.read_text(path, max_bytes=limit)
            if not ok:
                raise RuntimeError(text or "无法读取文件")
            return text.encode("utf-8")
        if self.remote is not None:
            # 绑定快照序列号，避免传输期间选择变化导致读取另一台设备。
            import base64
            text = self.command("head -c %d %s | base64" % (limit, ab.quote(path)))
            return base64.b64decode("".join(text.split()), validate=True)
        rc, text = self.adb.run(["shell", "head -c %d %s | base64" % (limit, ab.quote(path))],
                                serial=self.serial, timeout=60)
        if rc:
            raise RuntimeError(text)
        import base64
        return base64.b64decode("".join(text.split()), validate=True)


def endpoint_for(ctx, kind):
    current = ctx.current
    return FileEndpoint(kind, ctx.remote, ctx.adb,
                        current.serial if current is not None and current.usable else "")


TRASH_DIR = ".muxo-trash"


@dataclass
class FileDeletion:
    """Move a batch into a sibling directory and retain enough state to undo it."""

    endpoint: FileEndpoint
    directory: str
    names: list
    pending: list = field(default_factory=list, init=False)
    batch_id: str = field(default_factory=lambda: uuid.uuid4().hex, init=False)

    @property
    def staging(self):
        return self.endpoint.join(self.endpoint.join(self.directory, TRASH_DIR), self.batch_id)

    def matches(self, endpoint):
        return (endpoint.kind == self.endpoint.kind and
                (endpoint.kind == "windows" or
                 (endpoint.remote is self.endpoint.remote and
                  (endpoint.kind == "ssh" or endpoint.serial == self.endpoint.serial))))

    def move_to_trash(self):
        endpoint = self.endpoint
        endpoint.require()
        pathmod = os.path if endpoint.kind == "windows" else posixpath
        if any(name in ("", ".", "..", TRASH_DIR) or pathmod.basename(name) != name
               for name in self.names):
            raise ValueError("不能删除暂存区或无效的文件名")
        root = endpoint.join(self.directory, TRASH_DIR)
        if endpoint.kind == "windows":
            os.makedirs(root, exist_ok=True)
            info = os.lstat(root)
            if (stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("暂存区不能是链接：%s" % root)
            os.mkdir(self.staging)
        else:
            quoted_root, quoted_stage = map(ab.quote, (root, self.staging))
            result = endpoint.command(
                "umask 077; "
                "if [ ! -e {root} ] && [ ! -L {root} ]; then mkdir {root}; fi; "
                "if [ -d {root} ] && [ ! -L {root} ] && mkdir {stage}; "
                "then echo MUXO_TRASH_READY; else exit 1; fi".format(
                    root=quoted_root, stage=quoted_stage), timeout=30)
            if "MUXO_TRASH_READY" not in result.splitlines():
                raise RuntimeError("无法创建删除暂存区：%s" % root)
        for name in self.names:
            # A connection can drop after the move but before the reply.
            self.pending.append(name)
            self._move(name, self.directory, self.staging)

    def undo(self):
        for name in reversed(self.pending[:]):
            source = self.endpoint.join(self.staging, name)
            original = self.endpoint.join(self.directory, name)
            if self.endpoint.exists(source):
                self._move(name, self.staging, self.directory)
            elif not self.endpoint.exists(original):
                raise FileNotFoundError("找不到待恢复项目：%s" % source)
            self.pending.remove(name)
        try:
            if self.endpoint.kind == "windows":
                os.rmdir(self.staging)
            else:
                self.endpoint.command("rmdir %s" % ab.quote(self.staging), timeout=30)
        except (OSError, RuntimeError):
            pass  # A remaining directory never prevents recovery of its contents.

    def _move(self, name, source_dir, target_dir):
        endpoint = self.endpoint
        source, target = endpoint.join(source_dir, name), endpoint.join(target_dir, name)
        if endpoint.exists(target):
            raise FileExistsError("同名项目已存在：%s" % target)
        if endpoint.kind == "windows":
            os.rename(source, target)
            return
        # POSIX mv -i works with older BusyBox, too. The destination is a directory,
        # so mv preserves the basename. Check the result even on legacy adbd.
        result = endpoint.command(
            "if [ -d {directory} ] && mv -i {source} {directory} </dev/null && "
            "[ ! -e {source} ] && [ ! -L {source} ] && "
            "{{ [ -e {target} ] || [ -L {target} ]; }}; "
            "then echo MUXO_MOVED; else exit 1; fi".format(
                source=ab.quote(source), directory=ab.quote(target_dir), target=ab.quote(target)),
            timeout=60)
        if "MUXO_MOVED" not in result.splitlines():
            raise RuntimeError("无法移动：%s" % source)


def _check_result(result):
    ok, message = result
    if not ok:
        raise RuntimeError(message or "SFTP 传输失败")


def _copy_windows(source, destination):
    if os.path.isdir(source):
        shutil.copytree(source, destination)
    else:
        shutil.copy2(source, destination)


class TransferConflict(FileExistsError):
    def __init__(self, targets):
        super().__init__("目标已存在：%s" % "\n".join(targets))
        self.targets = targets


def _unused_name(endpoint, directory, name):
    stem, suffix = posixpath.splitext(name)
    candidate = name
    number = 1
    while endpoint.exists(endpoint.join(directory, candidate)):
        candidate = "%s (%d)%s" % (stem, number, suffix)
        number += 1
    return candidate


def _transfer_with_conflict(source, destination, path, directory, name, policy):
    # Complete the copy before moving the existing destination out of the way.
    stage = destination.join(directory, ".muxo-transfer-" + uuid.uuid4().hex)
    destination.mkdir(stage)
    backup = None
    target = destination.join(directory, name)
    try:
        transfer_paths(source, destination, [path], stage)
        staged = destination.join(stage, name)
        if policy == "rename":
            name = _unused_name(destination, directory, name)
            target = destination.join(directory, name)
        try:
            if policy == "backup" and destination.exists(target):
                backup = destination.join(directory, _unused_name(destination, directory, name + ".bak"))
                destination.move_no_replace(target, backup)
            destination.move_no_replace(staged, target)
        except Exception as error:
            if backup is not None:
                try:
                    if destination.exists(backup):
                        destination.move_no_replace(backup, target)
                except Exception as rollback:
                    raise RuntimeError("传输失败：%s\n旧文件备份保留在：%s\n恢复失败：%s"
                                       % (error, backup, rollback)) from error
            raise
        if backup is not None:
            return "%s（旧文件备份为 %s）" % (name, posixpath.basename(backup.replace("\\", "/")))
        return name
    finally:
        destination.delete([stage])


def transfer_paths(source, destination, paths, destination_dir, conflict_policy="error"):
    """Copy selected absolute paths, optionally preserving conflicts by backup or rename.

    Remote ADB uses a unique Ubuntu staging directory only for Windows bridges.
    Transfer/session identities are frozen before dispatch to background workers.
    """
    source.require()
    destination.require()
    if conflict_policy not in ("error", "backup", "rename"):
        raise ValueError("无效的同名文件处理方式")
    if not paths:
        return []
    if source.kind == "adb" and destination.kind == "adb":
        raise ValueError("请选择 Windows 或 SSH 作为另一侧")
    names = [(os.path.basename(p.rstrip("/\\")) if source.kind == "windows"
              else posixpath.basename(p.rstrip("/"))) for p in paths]
    if any(n in ("", ".", "..") or "/" in n or "\\" in n for n in names):
        raise ValueError("无效的文件名，或 Windows 不支持的路径名称")
    if len(set(n.casefold() if destination.kind == "windows" else n for n in names)) != len(names):
        raise ValueError("所选文件在目标端存在重名，请分开传输")
    targets = [destination.join(destination_dir, n) for n in names]
    conflicts = [target for target in targets if destination.exists(target)]
    if conflicts and conflict_policy == "error":
        raise TransferConflict(conflicts)
    if source.kind == destination.kind:
        pathmod = os.path if source.kind == "windows" else posixpath
        for path, target in zip(paths, targets):
            parent = pathmod.normcase(pathmod.abspath(path))
            child = pathmod.normcase(pathmod.abspath(target))
            if ((child == parent and conflict_policy != "rename") or
                    child.startswith(parent.rstrip("/\\") + pathmod.sep)):
                raise ValueError("不能复制到自身或自己的子目录")
    messages = []
    for path, name, target in zip(paths, names, targets):
        if conflict_policy != "error":
            messages.append(_transfer_with_conflict(
                source, destination, path, destination_dir, name, conflict_policy))
            continue
        if source.kind == "windows" and destination.kind == "windows":
            _copy_windows(path, target)
        elif source.kind == "windows" and destination.kind == "ssh":
            _check_result(destination.remote.upload_file(path, destination_dir))
        elif source.kind == "ssh" and destination.kind == "windows":
            _check_result(source.remote.download_file(path, destination_dir))
        elif source.kind == "ssh" and destination.kind == "ssh":
            if source.remote is not destination.remote:
                raise ValueError("两个 SSH 端必须属于当前连接")
            source.command("cp -a %s %s" % (ab.quote(path), ab.quote(target)), timeout=1800)
        elif source.kind == "ssh" and destination.kind == "adb":
            destination.adb_copy("push", path, destination_dir)
        elif source.kind == "adb" and destination.kind == "ssh":
            source.adb_copy("pull", path, destination_dir)
        else:
            device = source if source.kind == "adb" else destination
            if device.remote is None:
                device.adb_copy("pull" if source.kind == "adb" else "push",
                                path, destination_dir)
            else:
                stage = "/tmp/adbhost_transfer_%s" % uuid.uuid4().hex
                rc, out = device.remote.exec("mkdir %s" % ab.quote(stage), timeout=20)
                if rc:
                    raise RuntimeError(out or "无法创建传输临时目录")
                try:
                    staged = posixpath.join(stage, name)
                    if source.kind == "windows":
                        _check_result(device.remote.upload_file(path, stage))
                        device.adb_copy("push", staged, destination_dir)
                    else:
                        device.adb_copy("pull", path, stage)
                        _check_result(device.remote.download_file(staged, destination_dir))
                finally:
                    device.remote.exec("rm -rf %s" % ab.quote(stage), timeout=30)
        messages.append(name)
    return messages
