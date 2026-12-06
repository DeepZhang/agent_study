"""POSIX Shell 工具：进程组超时清理、有界输出；它不提供主机隔离。"""

import os
import selectors
import signal
import subprocess
from time import monotonic

from ..errors import ToolFailure
from ..models import ToolSpec
from .workspace import Workspace


SHELL_SPEC = ToolSpec(
    name="shell",
    description=("在工作目录内启动 /bin/sh 执行命令，支持管道和重定向。"
                 "可修改/删除文件及访问主机网络，必须显式授权 destructive 权限。"
                 "timeout_seconds 默认 10 秒，最多 30 秒；分别返回最多 4096 字节的 stdout/stderr。"
                 "执行完成不等于命令成功，请检查 exit_code；工作目录不是沙箱。"),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1, "maxLength": 8192},
            "cwd": {"type": "string", "minLength": 1, "maxLength": 1024, "default": "."},
            "timeout_seconds": {"type": "number", "minimum": 0.1, "maximum": 30, "default": 10},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    permission="destructive",
)


class ShellTool:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def execute(self, command: str, cwd: str = ".", timeout_seconds: float = 10) -> dict:
        if os.name != "posix":
            raise ToolFailure("UNSUPPORTED_PLATFORM", "当前 Shell 工具仅支持 Linux/macOS/WSL")
        if not command.strip() or "\0" in command:
            raise ToolFailure("INVALID_ARGUMENTS", "Shell 命令不能为空或包含空字符")
        directory = self.workspace.resolve(cwd)
        if not directory.is_dir():
            raise ToolFailure("INVALID_WORKING_DIRECTORY", "命令工作目录不存在或不是目录")
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        truncated = {"stdout": False, "stderr": False}
        deadline = monotonic() + timeout_seconds
        try:
            process = subprocess.Popen(
                ["/bin/sh", "-c", command], cwd=directory,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
                # 不自动继承父进程中的 API key、代理或 shell 启动脚本配置。
                env={"PATH": os.defpath, "LANG": "C.UTF-8"},
            )
        except OSError as error:
            raise ToolFailure("SHELL_START_ERROR", "无法启动 Shell 命令") from error
        try:
            with selectors.DefaultSelector() as selector:
                for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
                    selector.register(stream, selectors.EVENT_READ, name)
                while selector.get_map() or process.poll() is None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise ToolFailure("SHELL_TIMEOUT", "命令超时，已停止进程组；命令可能已产生副作用，未自动重试")
                    for key, _ in selector.select(timeout=min(remaining, 0.1)):
                        chunk = os.read(key.fileobj.fileno(), 4096)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        name = key.data
                        available = 4096 - len(buffers[name])
                        buffers[name].extend(chunk[:available])
                        truncated[name] = truncated[name] or len(chunk) > available
                exit_code = process.wait()
        finally:
            # 同时清理仍属于该进程组的后台子进程；主动脱离进程组的程序无法由此隔离。
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            process.stdout.close()
            process.stderr.close()
        return {"exit_code": exit_code, "stdout": buffers["stdout"].decode("utf-8", errors="replace"),
                "stderr": buffers["stderr"].decode("utf-8", errors="replace"),
                "stdout_truncated": truncated["stdout"], "stderr_truncated": truncated["stderr"]}
