"""The RITSU stack (deploy/ritsu) and multi-instance Vault sharing (#65)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client

from kasane.mcp_server import PROPOSE_TOOL, TOOL_NAME, WriteAccess, build_server
from kasane.retrieval.service import Level0RetrievalService
from kasane.trust import AgentContext, TrustService
from kasane.vault.repository import VaultRepository

ROOT = Path(__file__).resolve().parents[1]
STACK_SRC = ROOT / "deploy" / "ritsu"
REF = "vault://global/ritsu/shared-vault-check"


@pytest.fixture
def stack(tmp_path: Path) -> Path:
    target = tmp_path / "kasane-stack"
    subprocess.run(
        ["bash", str(STACK_SRC / "prepare-stack.sh"), str(target)],
        check=True,
        capture_output=True,
    )
    shutil.copy(target / ".env.example", target / ".env")
    return target


def test_prepare_stack_copies_files_and_source(stack: Path) -> None:
    for name in ("compose.yml", "Dockerfile", ".env.example", ".env", "acceptance.py"):
        assert (stack / name).is_file()
    assert (stack / "app" / "pyproject.toml").is_file()
    assert (stack / "app" / "src" / "kasane" / "mcp_server" / "http.py").is_file()
    assert (stack / "app" / "schemas" / "retrieval-request.schema.json").is_file()
    assert not list((stack / "app").rglob("__pycache__"))


def test_prepare_stack_refuses_to_overwrite(stack: Path) -> None:
    again = subprocess.run(
        ["bash", str(STACK_SRC / "prepare-stack.sh"), str(stack)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert again.returncode != 0
    assert "refusing to overwrite" in again.stderr


def test_env_example_holds_no_secrets() -> None:
    text = (STACK_SRC / ".env.example").read_text()
    for line in text.splitlines():
        if line and not line.startswith("#"):
            key = line.split("=", 1)[0].upper()
            assert not any(w in key for w in ("TOKEN", "SECRET", "PASSWORD", "KEY"))


# --- RITSU's compose policy (copy of src/admin/policy.py rules, 2026-12-01) -----
_HOST_KEYS = ("network_mode", "pid", "ipc", "uts", "userns_mode", "cgroup")
_UNSAFE_SECURITY_OPT = {
    "seccomp:unconfined",
    "apparmor:unconfined",
    "label:disable",
    "no-new-privileges:false",
}


def violations(config: dict[str, Any], stack_dir: Path) -> list[tuple[str, str]]:
    root = os.path.realpath(stack_dir)

    def inside(path: str) -> bool:
        try:
            return os.path.commonpath([path, root]) == root
        except ValueError:
            return False

    found: list[tuple[str, str]] = []
    for name, svc in sorted((config.get("services") or {}).items()):
        svc = svc or {}
        if svc.get("privileged"):
            found.append((name, "privileged"))
        if svc.get("cap_add"):
            found.append((name, "cap_add"))
        if svc.get("devices"):
            found.append((name, "devices"))
        for key in _HOST_KEYS:
            if svc.get(key) == "host":
                found.append((name, f"{key}_host"))
        for opt in svc.get("security_opt") or []:
            if str(opt).replace("=", ":") in _UNSAFE_SECURITY_OPT:
                found.append((name, "security_opt"))
        for vol in svc.get("volumes") or []:
            if not isinstance(vol, dict):
                found.append((name, "unrecognized_volume_form"))
            elif vol.get("type") == "bind":
                src = str(vol.get("source", ""))
                real = os.path.realpath(src)
                if src.endswith(".sock"):
                    found.append((name, "docker_sock"))
                elif not inside(real):
                    found.append((name, "bind_outside_stack"))
        build = svc.get("build")
        if build:
            context = build if isinstance(build, str) else (build or {}).get("context")
            if (
                context
                and "://" not in str(context)
                and not inside(os.path.realpath(os.path.join(root, str(context))))
            ):
                found.append((name, "build_context_outside_stack"))
    return found


def compose_config(stack: Path, *profiles: str) -> dict[str, Any]:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not available")
    args = ["docker", "compose", "--env-file", str(stack / ".env")]
    for profile in profiles:
        args += ["--profile", profile]
    # Interpolation must come from the stack's .env, not from the caller's shell.
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("KASANE_")}
    result = subprocess.run(
        [*args, "config", "--format", "json"],
        cwd=stack,
        capture_output=True,
        text=True,
        check=False,
        env=clean_env,
    )
    if result.returncode != 0 and "compose" in result.stderr.lower():
        pytest.skip("docker compose is not available")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)  # type: ignore[no-any-return]


def test_compose_passes_the_ritsu_policy_and_carries_labels(stack: Path) -> None:
    config = compose_config(stack, "write")

    assert violations(config, stack) == []
    services = config["services"]
    assert set(services) == {"kasane", "kasane-writer"}
    for name, port in (("kasane", 18100), ("kasane-writer", 18101)):
        svc = services[name]
        labels = svc["labels"]
        assert labels["ritsu.mcp.enable"] == "true"
        assert labels["ritsu.mcp.name"] == name
        assert labels["ritsu.mcp.endpoint"] == name
        assert labels["ritsu.mcp.upstream"] == f"http://127.0.0.1:{port}/mcp"
        # only the writer opts in to receive the gateway-set client id
        assert labels.get("ritsu.mcp.identity") == (
            "header" if name == "kasane-writer" else None
        )
        assert svc["ports"][0]["host_ip"] == "127.0.0.1"
        assert svc["healthcheck"]["test"][0] == "CMD"
        assert f"127.0.0.1:{port}" in svc["command"]
        assert "--transport" in svc["command"]


def test_only_the_writer_can_write_and_it_is_opt_in(stack: Path) -> None:
    default = compose_config(stack)
    with_write = compose_config(stack, "write")

    assert set(default["services"]) == {"kasane"}
    assert "--allow-write" not in default["services"]["kasane"]["command"]
    writer = with_write["services"]["kasane-writer"]["command"]
    assert "--allow-write" in writer
    # the actor of each write is the header the gateway sets, never a fixed identity
    assert writer[writer.index("--trusted-identity-header") + 1] == "X-Ritsu-Client"
    assert "--actor" not in writer and "--session" not in writer
    assert "--trusted-identity-header" not in default["services"]["kasane"]["command"]


def test_policy_checker_detects_violations(tmp_path: Path) -> None:
    bad = {
        "services": {
            "x": {
                "privileged": True,
                "cap_add": ["SYS_ADMIN"],
                "network_mode": "host",
                "volumes": [{"type": "bind", "source": "/etc"}],
                "build": {"context": ".."},
            }
        }
    }

    rules = {rule for _, rule in violations(bad, tmp_path / "stack")}

    assert rules == {
        "privileged",
        "cap_add",
        "network_mode_host",
        "bind_outside_stack",
        "build_context_outside_stack",
    }


def test_instances_share_one_vault_volume(tmp_path: Path) -> None:
    # The stack mounts one data volume into both services; here two server
    # instances (read-only and one writer) open the same Vault file.
    vault = tmp_path / "vault.db"
    reader = Level0RetrievalService(VaultRepository(vault), tmp_path / "r-index.db")
    writer_repo = VaultRepository(vault)
    writer = build_server(
        Level0RetrievalService(writer_repo, tmp_path / "w-index.db"),
        write=WriteAccess(
            TrustService(writer_repo),
            AgentContext(actor="ritsu-agent", session="ritsu-agent", model="m1"),
        ),
    )
    reader_server = build_server(reader)
    proposal = {
        "schema_version": "0.1",
        "knowledge_ref": REF,
        "knowledge_type": "procedure",
        "title": "Shared vault visibility check",
        "body": "A proposal written through the writer instance is visible to the reader.",
        "sources": [{"source_type": "session", "handle": "s"}],
    }
    request = {
        "schema_version": "0.1",
        "query": "Shared vault visibility check",
        "scope": ["global"],
        "mode": "fast",
        "min_trust": "T0",
        "budget": {"max_tokens": 4000, "max_bytes": 16000, "max_evidence_items": 3},
    }

    async def run() -> tuple[Any, Any]:
        async with Client(writer) as client:
            written = await client.call_tool(PROPOSE_TOOL, proposal)
        async with Client(reader_server) as client:
            read = await client.call_tool(TOOL_NAME, request)
        return written, read

    written, read = anyio.run(run)

    assert not written.is_error
    refs = [k["uri"] for k in read.structured_content["knowledge_refs"]]
    assert refs == [REF]


def test_compose_has_safe_defaults_when_env_is_empty(stack: Path) -> None:
    (stack / ".env").write_text("")  # nothing set: defaults must still be valid

    config = compose_config(stack, "write")

    reader = config["services"]["kasane"]["command"]
    assert "127.0.0.1:18100" in reader
    writer = config["services"]["kasane-writer"]["command"]
    assert "127.0.0.1:18101" in writer
    assert writer[writer.index("--trusted-identity-header") + 1] == "X-Ritsu-Client"
    assert writer[writer.index("--model") + 1] == "unspecified"


def test_ritsu_labels_are_literal_because_ritsu_does_not_expand_variables() -> None:
    """RITSU reads the labels with `docker compose config --no-interpolate`: a `${...}` in
    them makes the candidate invalid ("variables are not expanded"). Found on a real RITSU."""
    labels = [
        line.strip()
        for line in (STACK_SRC / "compose.yml").read_text().splitlines()
        if line.strip().startswith("ritsu.mcp.")
    ]
    assert len(labels) >= 9  # four per service plus the writer's identity
    assert [line for line in labels if "$" in line] == []


def test_ritsu_labels_are_literal_in_either_label_syntax() -> None:
    """Labels may also be written as a list (`- ritsu.mcp.x=...`): check that form too."""
    lines = [
        line.strip().lstrip("- ").strip()
        for line in (STACK_SRC / "compose.yml").read_text().splitlines()
        if "ritsu.mcp." in line and not line.strip().startswith("#")
    ]
    assert lines and [line for line in lines if "$" in line] == []


def test_the_writer_actor_is_not_configurable_anywhere_in_the_stack() -> None:
    """The actor comes from the gateway header. A fixed actor/session set through the
    environment would conflict with --trusted-identity-header and fail only at runtime."""
    compose = (STACK_SRC / "compose.yml").read_text()
    example = (STACK_SRC / ".env.example").read_text()
    for text in (compose, example):
        for name in ("KASANE_ACTOR", "KASANE_SESSION", "KASANE_WRITER_ACTOR"):
            assert name not in text
    assert "--actor" not in compose and "--session" not in compose


# -- the approval page as a standing service (#114) ------------------------------
def test_the_review_page_is_an_opt_in_service_that_is_not_an_mcp_upstream(
    stack: Path,
) -> None:
    default = compose_config(stack)
    review = compose_config(stack, "review")

    assert "kasane-review" not in default["services"]
    assert violations(review, stack) == []  # RITSU's compose rules still hold
    service = review["services"]["kasane-review"]
    # No registration labels: RITSU must not try to publish it as an MCP server.
    assert not [key for key in service.get("labels", {}) if key.startswith("ritsu.")]
    port = service["ports"][0]
    assert (port["host_ip"], port["published"], port["target"]) == (
        "127.0.0.1",
        "18200",
        8000,
    )
    assert [volume["source"] for volume in service["volumes"]] == ["kasane-data"]
    assert service["restart"] == "unless-stopped"
    command = service["command"]
    assert command[:2] == ["kasane-admin", "web"]
    hosts = [
        command[i + 1] for i, word in enumerate(command) if word == "--allowed-host"
    ]
    assert hosts == [
        "127.0.0.1:8000",
        "127.0.0.1:18200",
    ]  # the health check and the page
    assert "--token" not in command and "KASANE_REVIEW_PASSWORD" not in str(service)


def test_the_review_page_address_and_host_names_come_from_the_env_file(
    stack: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (stack / ".env").write_text(
        "KASANE_REVIEW_BIND=192.0.2.10\n"
        "KASANE_REVIEW_PORT=19000\n"
        "KASANE_REVIEW_HOST=review.example:8443,192.0.2.10:19000\n"
    )

    service = compose_config(stack, "review")["services"]["kasane-review"]

    assert service["ports"][0]["host_ip"] == "192.0.2.10"
    assert service["ports"][0]["published"] == "19000"
    assert "review.example:8443,192.0.2.10:19000" in service["command"]


def test_the_proxy_flags_are_off_by_default_and_come_from_the_env_file(
    stack: Path,
) -> None:
    service = compose_config(stack, "review")["services"]["kasane-review"]
    command = service["command"]
    assert command[command.index("--forwarded-allow-ips") + 1] == ""
    assert service["environment"]["KASANE_ADMIN_COOKIE_SECURE"] == ""

    (stack / ".env").write_text(
        "KASANE_PROXY_IP=10.12.1.1\nKASANE_REVIEW_COOKIE_SECURE=1\n"
    )
    service = compose_config(stack, "review")["services"]["kasane-review"]
    command = service["command"]
    assert command[command.index("--forwarded-allow-ips") + 1] == "10.12.1.1"
    assert service["environment"]["KASANE_ADMIN_COOKIE_SECURE"] == "1"


def test_the_review_command_is_accepted_by_the_real_cli_and_needs_a_login(
    stack: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import uvicorn

    from kasane.admin import main as admin_main
    from kasane.admin_auth import (
        ScryptParams,
        default_credentials_path,
        make_credentials,
        write_credentials,
    )
    from kasane.vault.repository import VaultRepository

    (stack / ".env").write_text("KASANE_REVIEW_HOST=review.example:8443\n")
    command = compose_config(stack, "review")["services"]["kasane-review"]["command"]
    vault = tmp_path / "vault.db"
    VaultRepository(vault)
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(kw))

    # Without a login the page refuses to start and says how to create one.
    with pytest.raises(SystemExit) as exit_info:
        admin_main(["--vault", str(vault), *command[1:]])
    assert exit_info.value.code == 1
    assert "web-password" in capsys.readouterr().err
    assert started == []

    write_credentials(
        default_credentials_path(vault),
        make_credentials(
            "operator", "a long enough password", params=ScryptParams(2**4)
        ),
    )
    assert admin_main(["--vault", str(vault), *command[1:]]) == 0
    assert started[0]["host"] == "0.0.0.0" and started[0]["port"] == 8000
