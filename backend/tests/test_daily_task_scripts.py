import json
import os
import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Task Scheduler only")
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def run_script(name: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(PROJECT_ROOT / "scripts" / name), *arguments],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=15, check=False,
    )


def test_install_preview_uses_worker_in_interactive_daily_task():
    result = run_script("install-daily-task.ps1", "-At", "09:30", "-Preview")

    assert result.returncode == 0, result.stderr
    task = json.loads(result.stdout)
    assert task == {
        "task_name": "InterviewBankDailyCollection",
        "execute": "powershell.exe",
        "arguments": f'-NoProfile -ExecutionPolicy Bypass -File "{PROJECT_ROOT / "scripts" / "run-local.ps1"}" -Mode WorkerOnce',
        "working_directory": str(PROJECT_ROOT),
        "daily_at": "09:30",
        "at_logon": True,
        "interactive": True,
        "multiple_instances": "IgnoreNew",
        "start_when_available": True,
    }


def test_install_rejects_invalid_time_before_registration():
    result = run_script("install-daily-task.ps1", "-At", "25:99", "-Preview")

    assert result.returncode != 0


def test_remove_preview_identifies_only_own_task():
    result = run_script("remove-daily-task.ps1", "-Preview")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"task_name": "InterviewBankDailyCollection"}


def test_launch_preview_keeps_api_and_worker_on_the_same_explicit_data_and_config(tmp_path):
    env_file = tmp_path / 'deployment.env'
    env_file.write_text('DEEPSEEK_API_KEY=not-a-live-secret\n', encoding='utf-8')
    data_root = tmp_path / 'business-data'
    for mode in ('Api', 'WorkerOnce'):
        result = run_script('run-local.ps1', '-Mode', mode, '-DataRoot', str(data_root),
                            '-EnvFile', str(env_file), '-Preview')
        assert result.returncode == 0, result.stderr
        launch = json.loads(result.stdout)
        assert launch['data_root'] == str(data_root)
        assert launch['env_file'] == str(env_file)
        assert launch['code_root'] == str(PROJECT_ROOT)
        assert 'not-a-live-secret' not in result.stdout
        if mode == 'Api':
            assert launch['port'] == 8765
        else:
            assert launch['arguments'] == ['-m', 'app.jobs.worker', '--once']
