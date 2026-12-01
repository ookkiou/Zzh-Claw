"""
zzhclaw.tools - 工具定义
"""

import os
import re
import json
import time
import fnmatch
import glob
import threading
import fcntl
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional

from zzhclaw.runtime import ToolResult, command_environment, run_command

try:
    from ddgs import DDGS
    HAS_DDGS = True
except ImportError:
    HAS_DDGS = False

try:
    import requests
    from bs4 import BeautifulSoup
    HAS_WEB = True
except ImportError:
    HAS_WEB = False


# ===== 危险命令黑名单 =====
# 命中任一则 run_bash 直接拒绝执行（不依赖用户确认，避免习惯性按 Y）。
# 设计原则：只拦截"针对系统关键路径的破坏"和"远程代码直接执行"，
# 不拦截项目目录内的正常 rm/mv 等操作。
_DANGEROUS_PATTERNS = [
    # rm -rf 系统关键路径：单独的 / 后面必须是分隔符或 *；~/$HOME/系统目录后允许跟 / 继续路径
    (r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r)[a-zA-Z]*\s+"
     r"(/(?=\s|$|;|&&|\||\*)"
     r"|~(?=/|\s|$|;|&&|\|)"
     r"|\$HOME(?=/|\s|$|;|&&|\|)"
     r"|/(etc|usr|var|bin|sbin|opt|System|Library|Applications|dev|proc|sys)(?=/|\s|$|;|&&|\|))",
     "rm -rf 系统关键路径"),
    (r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*\s+/(?=\s|$|;|&&|\*)",
     "rm -r 根目录"),
    (r"\bsudo\s+rm\s+-[a-zA-Z]*r[a-zA-Z]*f|\bsudo\s+rm\s+-[a-zA-Z]*f[a-zA-Z]*r",
     "sudo rm -rf"),
    # 格式化 / 写块设备
    (r"\bmkfs(\.\w+)?\b", "格式化磁盘"),
    (r"\bdd\s+[^|]*\bof=/dev/(sd|nvme|hd|disk|rdisk)", "dd 写入块设备"),
    (r">\s*/dev/(sd|nvme|hd|disk|rdisk)", "覆写块设备"),
    # 关机 / 重启
    (r"\b(shutdown|reboot|halt|poweroff)\b", "关机/重启"),
    # fork 炸弹
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork 炸弹"),
    # 全局权限修改
    (r"\bchmod\s+(-[a-zA-Z]*R[a-zA-Z]*\s+)?777\s+/(\s|$|;|&&)", "全局 chmod 777 /"),
    (r"\bchown\s+-[a-zA-Z]*R[a-zA-Z]*\s+\S+\s+/(\s|$|;|&&)", "全局 chown /"),
    # 远程脚本直接执行
    (r"\b(curl|wget|fetch)\b[^|]*\|\s*(sudo\s+)?(ba|z|k|da)?sh\b", "远程脚本管道到 shell 执行"),
    # macOS 特有：关闭 SIP、删除系统完整性文件
    (r"\bcsrutil\s+disable\b", "关闭 macOS SIP"),
    # 历史清空 / 权限自杀
    (r"\bhistory\s+-c\b.*&&.*\brm\b", "清空历史并删除"),
]

_DANGEROUS_REGEX = [(re.compile(p, re.IGNORECASE), desc) for p, desc in _DANGEROUS_PATTERNS]


def check_dangerous_command(command: str) -> Optional[str]:
    """检查命令是否命中危险模式，返回描述，安全则返回 None"""
    for regex, desc in _DANGEROUS_REGEX:
        if regex.search(command):
            return desc
    return None


# ===== 工作目录管理 =====
@dataclass
class WorkspaceContext:
    """由 Agent 持有的工作目录与写入范围设置。"""

    cwd: str = field(default_factory=os.getcwd)
    sandbox: bool = True
    git_ceiling: Optional[str] = None


_active_workspace: ContextVar[WorkspaceContext | None] = ContextVar(
    "zzhclaw_workspace", default=None
)
# 未绑定 Agent 的直接工具调用保留线程隔离，不向 to_thread 传播可变默认对象。
_unbound_workspace = threading.local()


def _get_workspace() -> WorkspaceContext:
    """直接使用工具时保留当前上下文的默认工作区。"""
    workspace = _active_workspace.get()
    if workspace is not None:
        return workspace
    if not hasattr(_unbound_workspace, "workspace"):
        _unbound_workspace.workspace = WorkspaceContext()
    return _unbound_workspace.workspace


@contextmanager
def use_workspace(workspace: WorkspaceContext):
    """在 UI 或执行线程中绑定同一工作区，结束或异常时恢复原上下文。"""
    token = _active_workspace.set(workspace)
    try:
        yield workspace
    finally:
        _active_workspace.reset(token)


# ===== Skill 目录 =====
# 约定：<skills_dir>/<name>/SKILL.md，每个 SKILL.md 可带 YAML frontmatter（name/description）。
# 两级作用域：
#   - 项目级：<cwd>/.zzhclaw/skills（随仓库版本控制、团队共享，优先级更高）
#   - 全局级：~/.zzhclaw/skills（个人跨项目，可用 set_skills_dir 覆盖）
_GLOBAL_SKILLS_DIR = os.path.expanduser("~/.zzhclaw/skills")
_PROJECT_SKILLS_SUBDIR = os.path.join(".zzhclaw", "skills")

# 向后兼容旧名（指向全局目录）
_SKILLS_DIR = _GLOBAL_SKILLS_DIR


def set_skills_dir(path: str) -> str:
    """设置全局 skill 根目录，返回规范化绝对路径"""
    global _GLOBAL_SKILLS_DIR, _SKILLS_DIR
    _GLOBAL_SKILLS_DIR = os.path.abspath(os.path.expanduser(path))
    _SKILLS_DIR = _GLOBAL_SKILLS_DIR
    return _GLOBAL_SKILLS_DIR


def get_skills_dir() -> str:
    """获取全局 skill 根目录（向后兼容）"""
    return _GLOBAL_SKILLS_DIR


def get_skills_dirs() -> List[Dict[str, str]]:
    """返回按优先级排序的 skill 目录：[{scope, path}]，项目级在前。

    项目级目录基于当前工作目录（get_cwd()）动态推导，因此 /cd 后自动跟随。
    """
    return [
        {"scope": "project", "path": os.path.join(get_cwd(), _PROJECT_SKILLS_SUBDIR)},
        {"scope": "global", "path": _GLOBAL_SKILLS_DIR},
    ]

# 搜索时跳过的目录（grep/glob 用）
_IGNORE_DIRS = {
    ".git", ".venv", ".venv-1", "venv", "env", "ENV",
    "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".idea", ".vscode", ".trae", "dist", "build", ".eggs",
}


# ===== 工具风险分类（权限模式用）=====
# 只读工具：无副作用，smart 模式下自动批准
READONLY_TOOLS = {"read_file", "grep_files", "glob_files", "web_search", "fetch_webpage", "Skill"}
# 写/执行工具：有副作用，smart 模式下仍需确认
WRITE_TOOLS = {"write_file", "edit_file", "run_bash"}


def is_readonly_tool(name: str) -> bool:
    """判断工具是否只读（无副作用）"""
    return name in READONLY_TOOLS


def set_cwd(path: str) -> str:
    """设置工作目录，返回规范化绝对路径或错误信息"""
    abs_path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(abs_path):
        return ToolResult(f"错误: 目录不存在: {abs_path}", error_code="tool_error")
    _get_workspace().cwd = abs_path
    return abs_path


def get_cwd() -> str:
    """获取当前工作目录"""
    return _get_workspace().cwd


def set_sandbox(enabled: bool) -> None:
    """开关 write_file 沙箱（限制写入 cwd 内）"""
    _get_workspace().sandbox = enabled


def get_sandbox() -> bool:
    """返回当前工作区的写沙箱状态。"""
    return _get_workspace().sandbox


def _resolve_path(path: str) -> str:
    """解析路径：相对路径基于 cwd，绝对路径规范化"""
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(get_cwd(), path))


def _check_write_sandbox(resolved_path: str) -> Optional[str]:
    """写沙箱检查：路径必须在 cwd 内。返回错误信息或 None（放行）"""
    if not get_sandbox():
        return None
    real_target = os.path.realpath(resolved_path)
    real_cwd = os.path.realpath(get_cwd())
    if not (real_target == real_cwd or real_target.startswith(real_cwd + os.sep)):
        return ToolResult(
            f"错误: 写入被沙箱拒绝。目标 {resolved_path} 不在工作目录 {get_cwd()} 内。\n"
            "如需写入外部路径，请用 /sandbox off 关闭沙箱（谨慎）。",
            error_code="workspace_violation",
        )
    return None


def get_tools_with_cwd(*, read_file_ranges: bool = False) -> List[Dict[str, Any]]:
    """返回工具列表，描述里动态注入当前工作目录（让模型知道相对路径基准）"""
    cwd = get_cwd()
    sandbox_note = "（写沙箱已启用，只能写工作目录内）" if get_sandbox() else "（写沙箱已关闭）"
    tools = []
    for tool in TOOLS:
        t = json.loads(json.dumps(tool))  # 深拷贝，避免污染原 TOOLS
        name = t["function"]["name"]
        if name == "read_file":
            t["function"]["description"] += f"\n当前工作目录: {cwd}（相对路径基于此解析）"
            if read_file_ranges:
                t["function"]["description"] += (
                    "\n查找局部实现时，先用 grep_files 定位行号，再指定行范围读取附近内容。"
                    "省略行范围参数仍返回全文。"
                )
                for key, description in (
                    ("start_line", "起始行（从 1 开始，包含该行；默认 1）"),
                    ("end_line", "结束行（从 1 开始，包含该行；默认到文件末尾）"),
                ):
                    t["function"]["parameters"]["properties"][key] = {
                        "type": "integer",
                        "minimum": 1,
                        "description": description,
                    }
        elif name == "write_file":
            t["function"]["description"] += f"\n当前工作目录: {cwd}（相对路径基于此解析）{sandbox_note}"
        elif name == "run_bash":
            t["function"]["description"] += f"\n命令在工作目录下执行: {cwd}"
        elif name == "Skill":
            skills = list_skills()
            if skills:
                # 关键：把每个 skill 的 description 也注入，模型才能判断何时该加载
                lines = "\n".join(
                    f"  - {s['name']} [{s['scope']}]: {s['description'] or '（无描述）'}" for s in skills
                )
                t["function"]["description"] += (
                    "\n当前可用 skill（名称 [作用域]: 何时使用）:\n" + lines
                )
            else:
                dirs = "、".join(d["path"] for d in get_skills_dirs())
                t["function"]["description"] += f"\n当前无可用 skill（已扫描: {dirs}）"
        tools.append(t)
    return tools


# 工具定义
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件内容",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径"
                    }
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入文件内容（覆盖现有文件）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径"
                    },
                    "content": {
                        "type": "string",
                        "description": "文件内容"
                    }
                },
                "required": ["path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "增量编辑文件：用 new_text 精确替换 old_text。\n"
                "适用于修改现有文件的部分内容，比 write_file 全量覆写更省 token、更安全。\n"
                "要求：old_text 必须与文件内容精确匹配（含空格/缩进/换行），且默认必须唯一。\n"
                "若匹配多处，请提供更多上下文使其唯一，或设 replace_all=true 替换全部。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径（相对路径基于工作目录）"
                    },
                    "old_text": {
                        "type": "string",
                        "description": "要被替换的原文本（必须精确匹配）"
                    },
                    "new_text": {
                        "type": "string",
                        "description": "替换后的新文本"
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "是否替换所有匹配（默认 false，要求唯一匹配）",
                        "default": False
                    }
                },
                "required": ["path", "old_text", "new_text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_bash",
            "description": (
                "运行 bash 命令（带安全策略）\n"
                "以下行为会被拒绝：rm -rf 系统目录、mkfs、dd of=/dev/*、"
                "shutdown/reboot、fork 炸弹、chmod/chown -R /、curl|sh 等。\n"
                "若确需执行，请提示用户手动在终端运行。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要运行的命令"
                    }
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "联网搜索（用 DuckDuckGo）",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词"
                    },
                    "num_results": {
                        "type": "integer",
                        "description": "返回结果数量（默认 5）",
                        "default": 5
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_webpage",
            "description": "获取网页内容并提取文本",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "网页 URL"
                    },
                    "max_length": {
                        "type": "integer",
                        "description": "最大文本长度（默认 10000）",
                        "default": 10000
                    }
                },
                "required": ["url"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "grep_files",
            "description": (
                "在文件内容里搜索匹配正则表达式的行（类似 grep -rn）。\n"
                "自动跳过 .git/.venv/node_modules/__pycache__ 等目录。\n"
                "返回格式：相对路径:行号: 匹配行内容"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "搜索模式（正则表达式）"
                    },
                    "path": {
                        "type": "string",
                        "description": "搜索起始路径（文件或目录，默认工作目录）",
                        "default": "."
                    },
                    "include": {
                        "type": "string",
                        "description": "文件名 glob 过滤（如 *.py），可选"
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "最大结果数（默认 50）",
                        "default": 50
                    },
                    "ignore_case": {
                        "type": "boolean",
                        "description": "是否忽略大小写（默认 false）",
                        "default": False
                    }
                },
                "required": ["pattern"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "glob_files",
            "description": (
                "按 glob 模式查找文件路径（类似 find，支持 ** 递归）。\n"
                "自动跳过 .git/.venv/node_modules 等目录。\n"
                "返回相对工作目录的文件路径列表。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "glob 模式（如 **/*.py, src/*.js, *.md）"
                    },
                    "path": {
                        "type": "string",
                        "description": "搜索起始路径（默认工作目录）",
                        "default": "."
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "最大结果数（默认 100）",
                        "default": 100
                    }
                },
                "required": ["pattern"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "Skill",
            "description": (
                "加载一个可用的 skill（专业技能指令）。\n"
                "不传 name：返回所有可用 skill 的清单（名称+描述）；\n"
                "传入 name：返回该 skill 的完整指令正文，读取后应遵循其中步骤完成任务。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "要加载的 skill 名称；省略或传 'list' 则列出全部可用 skill"
                    }
                },
                "required": []
            }
        }
    }
]


@contextmanager
def _file_lock(path: str, timeout: float = 10.0):
    """对文件加排他锁，防止多 Agent 并发写时发生 lost-update。

    使用 <path>.lock 旁路锁文件（不锁原文件，避免 write 模式截断时死锁）。
    锁文件本身不删除——删除会产生新的竞态；*.lock 应加入 .gitignore。
    timeout: 等待锁的最大秒数，超时则抛出 TimeoutError。
    """
    lock_path = path + ".lock"
    lock_fd = open(lock_path, "w")
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等待文件锁超时（{timeout}s）: {path}")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            lock_fd.close()


_READ_FILE_MAX_CHARS = 50_000


def read_file(
    path: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int = _READ_FILE_MAX_CHARS,
) -> str:
    """读取全文或按从 1 开始的闭合行范围读取，并限制单次返回字符数。"""
    for key, line in (("start_line", start_line), ("end_line", end_line)):
        if line is not None and (type(line) is not int or line < 1):
            return ToolResult(f"错误: {key} 必须是正整数", error_code="invalid_arguments")
    if type(max_chars) is not int or max_chars < 1:
        return ToolResult("错误: max_chars 必须是正整数", error_code="invalid_arguments")
    start = start_line or 1
    if end_line is not None and end_line < start:
        return ToolResult("错误: end_line 不能小于 start_line", error_code="invalid_arguments")

    resolved = _resolve_path(path)
    try:
        with open(resolved, "r", encoding="utf-8") as f:
            if start_line is None and end_line is None:
                content = f.read(max_chars + 1)
                if len(content) <= max_chars:
                    return content
                notice = (
                    f"\n\n... (内容已截断，最多保留 {max_chars} 字符；"
                    "请先用 grep_files 定位或分段读取)"
                )
                return ToolResult(
                    content[:max_chars] + notice,
                    metadata={"truncated": True, "max_chars": max_chars},
                )
            lines = []
            total_chars = 0
            truncated = False
            actual_end = start - 1
            for number, line in enumerate(f, 1):
                if number < start:
                    continue
                entry = f"{number}: {line}"
                if total_chars + len(entry) > max_chars:
                    if not lines:
                        lines.append(entry[:max_chars])
                        actual_end = number
                    truncated = True
                    break
                lines.append(entry)
                total_chars += len(entry)
                actual_end = number
                if number == end_line:
                    break
    except (OSError, ValueError) as e:
        return ToolResult(f"错误: {e}", error_code="tool_error")
    if not lines:
        return ToolResult(f"错误: 第 {start} 行不存在", error_code="invalid_arguments")
    text = f"行 {start}–{actual_end}：\n" + "".join(lines)
    if truncated:
        notice = (
            f"\n\n... (内容已截断，最多保留 {max_chars} 字符；"
            "请缩小行范围或先用 grep_files 定位)"
        )
        return ToolResult(
            text + notice,
            metadata={"truncated": True, "max_chars": max_chars},
        )
    return text


def write_file(path: str, content: str) -> str:
    """写入文件（相对路径基于工作目录解析，带写沙箱和文件锁）"""
    resolved = _resolve_path(path)
    sandbox_err = _check_write_sandbox(resolved)
    if sandbox_err:
        return sandbox_err
    try:
        parent = os.path.dirname(resolved)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _file_lock(resolved):
            with open(resolved, "w", encoding="utf-8") as f:
                f.write(content)
        return f"成功写入: {resolved}"
    except TimeoutError as e:
        return ToolResult(
            f"错误: {e}（另一个任务正在写该文件，请稍后重试）", error_code="tool_error"
        )
    except Exception as e:
        return ToolResult(f"错误: {e}", error_code="tool_error")


def edit_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """增量编辑文件：用 new_text 精确替换 old_text（带写沙箱和文件锁）

    整个 read-modify-write 过程持有排他锁，防止并发 Agent 发生 lost-update。
    """
    resolved = _resolve_path(path)
    sandbox_err = _check_write_sandbox(resolved)
    if sandbox_err:
        return sandbox_err

    if old_text == new_text:
        return ToolResult(
            "错误: old_text 和 new_text 相同，无需修改", error_code="tool_error"
        )

    try:
        with _file_lock(resolved):
            # 读取原文件（持锁，确保读到的是最新内容）
            try:
                with open(resolved, "r", encoding="utf-8") as f:
                    content = f.read()
            except FileNotFoundError:
                return ToolResult(
                    f"错误: 文件不存在: {resolved}",
                    error_code="tool_error",
                )
            except Exception as e:
                return ToolResult(f"错误: 读取文件失败: {e}", error_code="tool_error")

            # 匹配检查
            count = content.count(old_text)
            if count == 0:
                return ToolResult(
                    f"错误: 未找到要替换的文本。\n"
                    "请确保 old_text 与文件内容精确匹配（包括空格、缩进、换行符）。\n"
                    "提示：可先用 read_file 查看文件实际内容，复制精确片段。",
                    error_code="tool_error",
                )
            if count > 1 and not replace_all:
                return ToolResult(
                    f"错误: 找到 {count} 处匹配，old_text 不唯一。\n"
                    "请提供更多上下文使其唯一，"
                    f"或设 replace_all=true 替换全部 {count} 处。",
                    error_code="tool_error",
                )

            # 执行替换
            if replace_all:
                new_content = content.replace(old_text, new_text)
                replaced = count
            else:
                new_content = content.replace(old_text, new_text, 1)
                replaced = 1

            # 写回（仍持锁）
            try:
                with open(resolved, "w", encoding="utf-8") as f:
                    f.write(new_content)
            except Exception as e:
                return ToolResult(f"错误: 写入失败: {e}", error_code="tool_error")

        return f"成功编辑: {resolved}（替换 {replaced} 处）"
    except TimeoutError as e:
        return ToolResult(
            f"错误: {e}（另一个任务正在编辑该文件，请稍后重试）",
            error_code="tool_error",
        )


def run_bash(command: str) -> str:
    """执行本地 shell，文字反馈兼容，附带结构化命令状态。"""
    danger = check_dangerous_command(command)
    if danger:
        return ToolResult(
            "错误: 命令被安全策略拒绝执行（命中：" + danger + "）。\n"
            f"原始命令：{command}\n"
            "如确需执行，请提示用户手动在终端运行，或拆分为更安全的子命令。",
            error_code="policy_rejected",
        )
    ceiling = _get_workspace().git_ceiling
    env = command_environment(git_ceiling=ceiling) if ceiling else None
    result = run_command(command, shell=True, cwd=get_cwd(), env=env, timeout=30)
    output = result.stdout
    if result.stderr:
        output += "\n" + result.stderr
    if result.status == "timeout":
        output += ("\n" if output else "") + "错误: 命令超时 (30秒)"
    elif result.status == "spawn_error":
        output += ("\n" if output else "") + f"错误: {result.error}"
    elif result.status == "capture_error":
        output += ("\n" if output else "") + "错误: 命令输出读取不完整"
    elif result.status == "cancelled":
        output += ("\n" if output else "") + "错误: 命令已取消"
    elif result.exit_code != 0:
        output += f"\n(退出码: {result.exit_code})"
    if result.stdout_truncated or result.stderr_truncated:
        output += "\n(输出已截断，每路最多保留 100000 字节)"
    return ToolResult(
        output or "(无输出)",
        error_code=result.error_code,
        metadata={"command": result.metadata()},
    )


def web_search(query: str, num_results: int = 5) -> str:
    """联网搜索"""
    if not HAS_DDGS:
        return ToolResult(
            "错误: 未安装 ddgs，请运行: pip3 install ddgs", error_code="tool_error"
        )
    try:
        # bing backend 对中文最稳定;失败则回退 duckduckgo
        try:
            results = DDGS().text(query, max_results=num_results, backend="bing")
        except Exception:
            results = DDGS().text(query, max_results=num_results, backend="duckduckgo")
        if not results:
            return "无搜索结果"
        output = f"搜索结果: {query}\n\n"
        for i, r in enumerate(results, 1):
            output += f"[{i}] {r.get('title', '无标题')}\n"
            output += f"    {r.get('href', '无链接')}\n"
            output += f"    {r.get('body', '无摘要')}\n\n"
        return output
    except Exception as e:
        return ToolResult(f"搜索错误: {e}", error_code="tool_error")


def fetch_webpage(url: str, max_length: int = 10000) -> str:
    """获取网页内容"""
    if not HAS_WEB:
        return ToolResult(
            "错误: 未安装 requests/beautifulsoup4，请运行: "
            "pip3 install requests beautifulsoup4",
            error_code="tool_error",
        )
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        }
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        # 提取文本
        for script in soup(["script", "style"]):
            script.decompose()
        text = soup.get_text(separator="\n", strip=True)
        # 清理多余空行
        lines = [line.strip() for line in text.splitlines()]
        text = "\n".join(line for line in lines if line)
        # 截断
        if len(text) > max_length:
            text = text[:max_length] + f"\n\n(已截断，超过 {max_length} 字符)"
        return f"网页: {url}\n\n{text}"
    except Exception as e:
        return ToolResult(f"获取网页错误: {e}", error_code="tool_error")


def _scan_grep_file(
    fpath: str,
    display_path: str,
    regex: re.Pattern[str],
    matches: List[str],
    max_results: int,
) -> int:
    """扫描单个文件并追加匹配行；成功打开返回 1，无法读取返回 0。"""
    try:
        with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
            for lineno, line in enumerate(f, 1):
                if regex.search(line):
                    matches.append(f"{display_path}:{lineno}: {line.rstrip()}")
                    if len(matches) >= max_results:
                        break
        return 1
    except OSError:
        return 0


def grep_files(pattern: str, path: str = ".", include: Optional[str] = None,
               max_results: int = 50, ignore_case: bool = False) -> str:
    """在文件或目录内容里搜索匹配正则的行（类似 grep -rn）"""
    search_root = _resolve_path(path)
    is_dir = os.path.isdir(search_root)
    is_file = os.path.isfile(search_root)
    if not is_dir and not is_file:
        return ToolResult(f"错误: 目录不存在: {search_root}", error_code="tool_error")

    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as e:
        return ToolResult(f"错误: 无效的正则表达式: {e}", error_code="tool_error")

    matches: List[str] = []
    files_scanned = 0
    if is_file:
        fname = os.path.basename(search_root)
        if not include or fnmatch.fnmatch(fname, include):
            cwd = os.path.normpath(get_cwd())
            try:
                rel = os.path.relpath(search_root, cwd)
                display = search_root if rel.startswith("..") else rel
            except ValueError:
                display = search_root
            files_scanned += _scan_grep_file(
                search_root, display, regex, matches, max_results
            )
    else:
        for root, dirs, files in os.walk(search_root):
            # 原地修改 dirs 跳过忽略目录（影响 os.walk 后续遍历）
            dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS and not d.endswith(".egg-info")]
            for fname in files:
                if include and not fnmatch.fnmatch(fname, include):
                    continue
                fpath = os.path.join(root, fname)
                rel = os.path.relpath(fpath, search_root)
                files_scanned += _scan_grep_file(
                    fpath, rel, regex, matches, max_results
                )
                if len(matches) >= max_results:
                    break
            if len(matches) >= max_results:
                break

    if not matches:
        return f"未找到匹配: {pattern}（扫描了 {files_scanned} 个文件）"

    header = f"找到 {len(matches)} 处匹配（模式: {pattern}）:\n\n"
    return header + "\n".join(matches)


def glob_files(pattern: str, path: str = ".", max_results: int = 100) -> str:
    """按 glob 模式查找文件路径（支持 ** 递归）"""
    search_root = _resolve_path(path)
    if not os.path.isdir(search_root):
        return ToolResult(f"错误: 目录不存在: {search_root}", error_code="tool_error")

    full_pattern = os.path.join(search_root, pattern)
    try:
        results = glob.glob(full_pattern, recursive=True)
    except Exception as e:
        return ToolResult(f"错误: glob 失败: {e}", error_code="tool_error")

    # 过滤忽略目录里的结果，转为相对路径
    filtered: List[str] = []
    for r in results:
        rel = os.path.relpath(r, search_root)
        parts = rel.split(os.sep)
        if any(p in _IGNORE_DIRS or p.endswith(".egg-info") for p in parts):
            continue
        filtered.append(rel)
        if len(filtered) >= max_results:
            break

    if not filtered:
        return f"未找到匹配文件: {pattern}"

    filtered.sort()
    header = f"找到 {len(filtered)} 个文件（模式: {pattern}）:\n\n"
    return header + "\n".join(filtered)


def _parse_frontmatter(text: str):
    """轻量解析 SKILL.md 的 YAML frontmatter（仅支持 key: value 单行）。

    返回 (meta: dict, body: str)。无 frontmatter 时 meta 为空、body 为原文。
    """
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        close_idx = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                close_idx = i
                break
        if close_idx is not None:
            meta: Dict[str, str] = {}
            for line in lines[1:close_idx]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip().strip("\"'")
            body = "\n".join(lines[close_idx + 1:]).lstrip("\n")
            return meta, body
    return {}, text


def list_skills() -> List[Dict[str, str]]:
    """扫描项目级 + 全局级 skill 目录，返回 [{name, description, dir, scope, path}]。

    同名 skill 项目级优先（覆盖全局级）；目录不存在则跳过。
    """
    result: List[Dict[str, str]] = []
    seen = set()
    for d in get_skills_dirs():  # 项目级在前，先加入者胜出
        scope, base = d["scope"], d["path"]
        if not os.path.isdir(base):
            continue
        for entry in sorted(os.listdir(base)):
            skill_path = os.path.join(base, entry, "SKILL.md")
            if not os.path.isfile(skill_path):
                continue
            try:
                with open(skill_path, "r", encoding="utf-8") as f:
                    meta, _ = _parse_frontmatter(f.read())
            except Exception:
                meta = {}
            name = meta.get("name", entry)
            if name in seen:
                continue  # 已被更高优先级作用域占用
            seen.add(name)
            result.append({
                "name": name,
                "description": meta.get("description", ""),
                "dir": entry,
                "scope": scope,
                "path": skill_path,
            })
    return result


def load_skill(name: str) -> str:
    """读取指定 skill 的 SKILL.md（项目级优先），返回带标题的指令正文（含目录穿越防护）。"""
    safe = os.path.basename(name)  # 防 ../ 目录穿越

    # 1. 优先按 list_skills 结果匹配（尊重 name 字段与作用域优先级）
    target_path = None
    target_scope = None
    for s in list_skills():
        if s["name"] == safe or s["dir"] == safe:
            target_path = s["path"]
            target_scope = s["scope"]
            break

    # 2. 兜底：直接按目录名在各作用域下找
    if target_path is None:
        for d in get_skills_dirs():
            candidate = os.path.join(d["path"], safe, "SKILL.md")
            if os.path.isfile(candidate):
                target_path = candidate
                target_scope = d["scope"]
                break

    if target_path is None:
        avail = ", ".join(s["name"] for s in list_skills()) or "（无）"
        return ToolResult(
            f"错误: 未找到 skill '{name}'。可用 skill: {avail}", error_code="tool_error"
        )

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        return ToolResult(f"错误: 读取 skill 失败: {e}", error_code="tool_error")
    meta, body = _parse_frontmatter(content)
    header = f"[已加载 skill: {meta.get('name', safe)}（{target_scope}）]\n"
    if meta.get("description"):
        header += f"描述: {meta['description']}\n"
    header += "\n请按以下指令执行：\n\n"
    return header + body


def skill_tool(name: Optional[str] = None) -> str:
    """Skill 工具入口：无 name → 列出全部；有 name → 加载该 skill。"""
    if not name or name.strip().lower() in ("list", "ls", ""):
        skills = list_skills()
        if not skills:
            dirs = "、".join(f"{d['scope']}({d['path']})" for d in get_skills_dirs())
            return (
                f"当前没有可用的 skill。已扫描目录：{dirs}。\n"
                "每个 skill 形如 <目录>/<name>/SKILL.md。"
            )
        out = "可用的 skill：\n\n"
        for s in skills:
            out += f"- [{s['scope']}] {s['name']}: {s['description'] or '（无描述）'}\n"
        out += "\n使用方式：再次调用 Skill 工具并传入 name 加载具体指令。"
        return out
    return load_skill(name)


_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def create_skill(name: str, scope: str = "project") -> tuple:
    """在指定作用域创建 skill 模板。返回 (ok: bool, message: str)。

    scope: project → <cwd>/.zzhclaw/skills/<name>；global → ~/.zzhclaw/skills/<name>
    """
    name = (name or "").strip()
    if not name:
        return False, "错误: skill 名称不能为空"
    if not _SKILL_NAME_RE.match(name):
        return False, f"错误: skill 名称只能含字母/数字/-/_，收到 '{name}'"
    if scope not in ("project", "global"):
        return False, f"错误: 无效作用域 '{scope}'（可选 project|global）"

    base = os.path.join(get_cwd(), _PROJECT_SKILLS_SUBDIR) if scope == "project" else _GLOBAL_SKILLS_DIR
    skill_dir = os.path.join(base, name)
    skill_path = os.path.join(skill_dir, "SKILL.md")
    if os.path.exists(skill_path):
        return False, f"错误: skill 已存在: {skill_path}"
    try:
        os.makedirs(skill_dir, exist_ok=True)
        template = (
            "---\n"
            f"name: {name}\n"
            'description: 写清楚“何时该用这个 skill”的触发条件，模型据此决定是否加载\n'
            "---\n"
            f"# {name} Skill\n\n"
            "在此写 skill 的具体指令步骤。\n"
        )
        with open(skill_path, "w", encoding="utf-8") as f:
            f.write(template)
    except Exception as e:
        return False, f"错误: 创建失败: {e}"
    return True, (
        f"已创建 {scope} skill: {skill_path}\n"
        "请编辑该文件的 description（触发条件）和正文（指令）。"
    )


def _dispatch_tool(name: str, args: Dict[str, Any], *, read_file_ranges: bool) -> str:
    """执行工具"""
    if name == "read_file":
        if read_file_ranges:
            return read_file(
                args["path"], start_line=args.get("start_line"), end_line=args.get("end_line")
            )
        return read_file(args["path"])
    elif name == "write_file":
        return write_file(args["path"], args["content"])
    elif name == "edit_file":
        return edit_file(
            args["path"],
            args["old_text"],
            args["new_text"],
            args.get("replace_all", False),
        )
    elif name == "run_bash":
        return run_bash(args["command"])
    elif name == "web_search":
        return web_search(args["query"], args.get("num_results", 5))
    elif name == "fetch_webpage":
        return fetch_webpage(args["url"], args.get("max_length", 10000))
    elif name == "grep_files":
        return grep_files(
            args["pattern"],
            args.get("path", "."),
            args.get("include"),
            args.get("max_results", 50),
            args.get("ignore_case", False),
        )
    elif name == "glob_files":
        return glob_files(
            args["pattern"],
            args.get("path", "."),
            args.get("max_results", 100),
        )
    elif name == "Skill":
        return skill_tool(args.get("name"))
    else:
        return ToolResult(f"未知工具: {name}", error_code="unknown_tool")


def execute_tool(
    name: str, args: Dict[str, Any], *, read_file_ranges: bool = False
) -> str:
    result = _dispatch_tool(name, args, read_file_ranges=read_file_ranges)
    if isinstance(result, ToolResult):
        return result
    return ToolResult(result)
