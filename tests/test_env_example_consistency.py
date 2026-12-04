""".env.example 的键必须都能在 infra/config.py 找到。

pydantic-settings 的 extra="ignore" 会静默忽略不认识的键 —— 模板里写一个
不存在的开关，用户照着配了、以为生效，其实什么都没发生。
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_env_example_matches_config():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_env_example.py")],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert result.returncode == 0, result.stdout + result.stderr
