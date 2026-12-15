"""Tests for Photon AI Gateway defaults, OpenRouter fallback, and session_id patching."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.config.loader import load_config, resolve_config_env_vars
from nanobot.providers.base import ProviderCallContext
from nanobot.providers.factory import make_provider
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.channels.photon import runtime as _photon_runtime  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / "docker" / "entrypoint.sh"


def _run_entrypoint(
    tmp_path: Path,
    extra_env: dict[str, str],
    config_text: str | None = None,
) -> dict[str, str]:
    """Run entrypoint.sh up to `exec nanobot ...` by shadowing `nanobot` on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    env_dump = tmp_path / "resolved.env"
    shim = bin_dir / "nanobot"
    shim.write_text(
        "#!/bin/sh\n"
        f"env > {str(env_dump)!r}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    home_dir = tmp_path / "home"
    (home_dir / ".nanobot").mkdir(parents=True, exist_ok=True)
    # Copy config.json into the path entrypoint expects by pre-seeding it or overriding /opt
    # Entrypoint copies from /opt/nanobot-photon/config.json if missing; seed config.json here
    # so the test runs without root /opt access, and validate the repo's docker/config.json.
    (home_dir / ".nanobot" / "config.json").write_text(
        config_text if config_text is not None else (REPO_ROOT / "docker" / "config.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "HOME": str(home_dir),
        "PHOTON_PROJECT_ID": "pho_prj_test",
        "PHOTON_API_KEY": "pho_sk_test",
        **extra_env,
    }
    proc = subprocess.run(
        ["sh", str(ENTRYPOINT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"entrypoint failed ({proc.returncode}): {proc.stderr}")

    parsed: dict[str, str] = {}
    for line in env_dump.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            parsed[k] = v
    return parsed


def test_entrypoint_defaults_to_photon_ai_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = _run_entrypoint(tmp_path, {"PHOTON_API_URL": "https://api.staging.photon.codes"})
    for key in (
        "NANOBOT_PROVIDER",
        "NANOBOT_API_KEY",
        "NANOBOT_API_BASE",
        "NANOBOT_OPENROUTER_API_KEY",
        "NANOBOT_MODEL",
    ):
        monkeypatch.setenv(key, resolved[key])

    cfg = resolve_config_env_vars(load_config(tmp_path / "home" / ".nanobot" / "config.json"))
    assert cfg.agents.defaults.provider == "custom"
    assert cfg.agents.defaults.model == "photon/interaction"
    assert cfg.providers.custom.api_key == "pho_sk_test"
    assert cfg.providers.custom.api_base == "https://api.staging.photon.codes/v1/projects/pho_prj_test/ai/v1"
    provider = make_provider(cfg)
    assert isinstance(provider, OpenAICompatProvider)
    assert provider.api_key == "pho_sk_test"
    assert provider.api_base == "https://api.staging.photon.codes/v1/projects/pho_prj_test/ai/v1"
    assert provider.default_model == "photon/interaction"


def test_entrypoint_with_picked_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = _run_entrypoint(tmp_path, {"MODEL": "openai/gpt-6.1-terra"})
    for key in (
        "NANOBOT_PROVIDER",
        "NANOBOT_API_KEY",
        "NANOBOT_API_BASE",
        "NANOBOT_OPENROUTER_API_KEY",
        "NANOBOT_MODEL",
    ):
        monkeypatch.setenv(key, resolved[key])

    cfg = resolve_config_env_vars(load_config(tmp_path / "home" / ".nanobot" / "config.json"))
    assert cfg.agents.defaults.provider == "custom"
    assert cfg.agents.defaults.model == "openai/gpt-6.1-terra"
    assert cfg.providers.custom.api_base == "https://api.photon.codes/v1/projects/pho_prj_test/ai/v1"
    provider = make_provider(cfg)
    assert isinstance(provider, OpenAICompatProvider)
    assert provider.default_model == "openai/gpt-6.1-terra"


def test_entrypoint_with_openrouter_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = _run_entrypoint(
        tmp_path,
        {"MODEL": "photon/interaction", "OPENROUTER_API_KEY": "sk-or-v1-test-key"},
    )
    for key in (
        "NANOBOT_PROVIDER",
        "NANOBOT_API_KEY",
        "NANOBOT_API_BASE",
        "NANOBOT_OPENROUTER_API_KEY",
        "NANOBOT_MODEL",
    ):
        monkeypatch.setenv(key, resolved[key])

    cfg = resolve_config_env_vars(load_config(tmp_path / "home" / ".nanobot" / "config.json"))
    assert cfg.agents.defaults.provider == "openrouter"
    assert cfg.agents.defaults.model == "anthropic/claude-sonnet-5.5"
    assert cfg.providers.openrouter.api_key == "sk-or-v1-test-key"
    provider = make_provider(cfg)
    assert isinstance(provider, OpenAICompatProvider)
    assert provider.api_key == "sk-or-v1-test-key"
    assert provider.default_model == "anthropic/claude-sonnet-5.5"


def test_entrypoint_rejects_bad_openrouter_key(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="sk-or-"):
        _run_entrypoint(tmp_path, {"OPENROUTER_API_KEY": "invalid-key"})


def test_provider_patch_adds_session_id_without_photon_headers() -> None:
    provider = OpenAICompatProvider(
        api_key="pho_sk_test",
        api_base="https://api.photon.codes/v1/projects/pho_prj_test/ai/v1",
        default_model="photon/interaction",
    )
    ctx = RequestContext(
        channel="photon",
        chat_id="spc_123",
        message_id="msg_456",
        session_key="photon:spc_123",
    )
    with request_context(ctx):
        headers = provider._opencode_affinity_headers(
            ProviderCallContext(session_id="photon:spc_123")
        )
        kwargs = provider._build_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            model="photon/interaction",
            max_tokens=100,
            temperature=0.7,
            reasoning_effort=None,
            tool_choice=None,
            extra_headers=headers,
        )

    assert headers is None
    assert "extra_headers" not in kwargs or (
        "Photon-Message-Id" not in kwargs["extra_headers"]
        and "Photon-Space-Id" not in kwargs["extra_headers"]
    )
    assert kwargs["extra_body"]["session_id"] == "photon:spc_123"

    outside = provider._build_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        model="photon/interaction",
        max_tokens=100,
        temperature=0.7,
        reasoning_effort=None,
        tool_choice=None,
    )
    assert "extra_body" not in outside


def test_entrypoint_with_openrouter_key_uses_picked_model(tmp_path: Path) -> None:
    resolved = _run_entrypoint(
        tmp_path,
        {"MODEL": "openai/gpt-6.1-terra", "OPENROUTER_API_KEY": "sk-or-v1-test-key"},
    )
    assert resolved["NANOBOT_PROVIDER"] == "openrouter"
    assert resolved["NANOBOT_MODEL"] == "openai/gpt-6.1-terra"
    assert resolved["OPENROUTER_MODEL"] == "openai/gpt-6.1-terra"


def test_provider_patch_skips_openrouter_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _run_entrypoint(tmp_path, {"OPENROUTER_API_KEY": "sk-or-v1-test-key"})
    for key in (
        "NANOBOT_PROVIDER",
        "NANOBOT_API_KEY",
        "NANOBOT_API_BASE",
        "NANOBOT_OPENROUTER_API_KEY",
        "NANOBOT_MODEL",
        "OPENROUTER_API_KEY",
        "OPENROUTER_MODEL",
    ):
        if key in resolved:
            monkeypatch.setenv(key, resolved[key])
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test-key")

    cfg = resolve_config_env_vars(load_config(tmp_path / "home" / ".nanobot" / "config.json"))
    provider = make_provider(cfg)
    assert isinstance(provider, OpenAICompatProvider)

    ctx = RequestContext(
        channel="photon",
        chat_id="spc_123",
        message_id="msg_456",
        session_key="photon:spc_123",
    )
    with request_context(ctx):
        kwargs = provider._build_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            model="anthropic/claude-sonnet-5.5",
            max_tokens=100,
            temperature=0.7,
            reasoning_effort=None,
            tool_choice=None,
        )

    assert "extra_body" not in kwargs or "session_id" not in kwargs["extra_body"]


def test_upgrade_from_legacy_volume_config_with_openrouter_key_and_no_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_config = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "show", "origin/main:docker/config.json"],
        text=True,
    )
    resolved = _run_entrypoint(
        tmp_path,
        {"OPENROUTER_API_KEY": "sk-or-v1-legacy-key"},
        config_text=legacy_config,
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-legacy-key")
    monkeypatch.setenv("OPENROUTER_MODEL", resolved["OPENROUTER_MODEL"])

    cfg = resolve_config_env_vars(load_config(tmp_path / "home" / ".nanobot" / "config.json"))
    assert cfg.agents.defaults.provider == "openrouter"
    assert cfg.agents.defaults.model == "anthropic/claude-sonnet-5.5"
    assert cfg.providers.openrouter.api_key == "sk-or-v1-legacy-key"


def test_upgrade_from_legacy_volume_config_without_openrouter_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_config = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "show", "origin/main:docker/config.json"],
        text=True,
    )
    resolved = _run_entrypoint(tmp_path, {}, config_text=legacy_config)
    for key in ("NANOBOT_PROVIDER", "NANOBOT_API_KEY", "NANOBOT_API_BASE", "NANOBOT_OPENROUTER_API_KEY", "NANOBOT_MODEL"):
        monkeypatch.setenv(key, resolved[key])

    data_dir = tmp_path / "home" / ".nanobot"
    assert (data_dir / "config.json.openrouter.bak").read_text(encoding="utf-8") == legacy_config
    cfg = resolve_config_env_vars(load_config(data_dir / "config.json"))
    assert cfg.agents.defaults.provider == "custom"
    assert cfg.agents.defaults.model == "photon/interaction"
    assert cfg.providers.custom.api_base == "https://api.photon.codes/v1/projects/pho_prj_test/ai/v1"
