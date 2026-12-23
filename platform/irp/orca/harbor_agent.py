"""Harbor custom agent: runs the incident platform inside an ORCA task container.

The platform is copied into the task container and run there as a batch job, so it reaches the
task's telemetry over the container's own network (Prometheus, Jaeger, OpenSearch by DNS name).
Written against the `harbor` 0.31 `BaseAgent` interface. Harbor is not a platform dependency:
install it separately to run this module.

Register with Harbor as a custom agent: `irp.orca.harbor_agent:IrpOrcaAgent`.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

REPO_ROOT = Path(__file__).resolve().parents[3]
# Under /tmp because the agent user cannot write to /opt.
CONTAINER_ROOT = "/tmp/irp"
VENV = f"{CONTAINER_ROOT}/venv"
INSTRUCTION_PATH = f"{CONTAINER_ROOT}/instruction.md"
REPORT_PATH = "/app/report.md"  # pre-created writable by the ORCA entrypoint
ARTIFACTS_DIR = "/logs/agent/irp"
ENV_READY_FILE = "/tmp/env-ready"  # written by the ORCA entrypoint once services are up

# Defaults for the task network. Override with `extra_env` if the snapshot exposes other names.
CONTAINER_ENV = {
    "DATABASE_URL": f"sqlite:///{CONTAINER_ROOT}/irp.db",
    "GRAFANA_URL": "http://frontend-proxy:8080/grafana",
    "GRAFANA_USER": "admin",
    "GRAFANA_PASSWORD": "admin",
    "PROMETHEUS_URL": "http://prometheus:9090",
    "OPENSEARCH_URL": "http://opensearch:9200",
    "JAEGER_URL": "http://jaeger:16686",
    "LOKI_URL": "",
    "ORCA_LOOKBACK_S": "86400",
    "TARGET_PROFILE": f"{CONTAINER_ROOT}/targets/orca-astronomy-shop.yaml",
    "RUNBOOKS_PATH": f"{CONTAINER_ROOT}/runbooks",
    "PYTHONPATH": f"{CONTAINER_ROOT}/platform",
    "PYTHONUNBUFFERED": "1",
}
# Forwarded from the host. Never logged or written into the container's command lines.
FORWARDED_ENV = ("OPENAI_API_KEY", "OPENAI_MODEL", "EMBEDDING_MODEL")


class IrpOrcaAgent(BaseAgent):
    @staticmethod
    def name() -> str:
        return "irp-orca"

    def version(self) -> str | None:
        return "0.1.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        await environment.exec(f"mkdir -p {CONTAINER_ROOT}/platform {CONTAINER_ROOT}/targets "
                               f"{CONTAINER_ROOT}/runbooks {ARTIFACTS_DIR}", timeout_sec=120)
        await environment.upload_dir(REPO_ROOT / "platform" / "irp", f"{CONTAINER_ROOT}/platform/irp")
        await environment.upload_file(REPO_ROOT / "platform" / "requirements.txt",
                                      f"{CONTAINER_ROOT}/platform/requirements.txt")
        await environment.upload_dir(REPO_ROOT / "targets", f"{CONTAINER_ROOT}/targets")
        await environment.upload_dir(REPO_ROOT / "runbooks", f"{CONTAINER_ROOT}/runbooks")
        result = await environment.exec(
            f"python3 -m venv {VENV} && {VENV}/bin/pip install -q -r {CONTAINER_ROOT}/platform/requirements.txt",
            timeout_sec=900)
        if result.return_code != 0:
            raise RuntimeError(f"installing the platform in the task container failed: {result.stderr or result.stdout}")

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        api_key = os.environ.get("OPENAI_API_KEY") or self._extra_env.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY must be set on the host: the investigation and report use the model")

        wait = await environment.exec(
            f"for i in $(seq 1 180); do [ -f {ENV_READY_FILE} ] && exit 0; sleep 5; done; exit 1",
            timeout_sec=1000)
        if wait.return_code != 0:
            raise RuntimeError("task environment did not become ready (no /tmp/env-ready)")

        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write(instruction)
            local_instruction = Path(fh.name)
        try:
            await environment.exec(f"mkdir -p {CONTAINER_ROOT}", timeout_sec=60)
            await environment.upload_file(local_instruction, INSTRUCTION_PATH)
        finally:
            local_instruction.unlink(missing_ok=True)

        env = {**CONTAINER_ENV, **self._extra_env}
        env.update({k: os.environ[k] for k in FORWARDED_ENV if k in os.environ})
        env["OPENAI_API_KEY"] = api_key
        command = (f"{VENV}/bin/python -m irp.orca.driver --instruction {INSTRUCTION_PATH} "
                   f"--report {REPORT_PATH} --artifacts {ARTIFACTS_DIR} > {ARTIFACTS_DIR}/driver.log 2>&1")
        result = await environment.exec(command, env=env, timeout_sec=3000)

        # A platform failure is recorded, not raised: it should score as a miss, not an infra error.
        context.metadata = {**(context.metadata or {}), "irp_exit_code": result.return_code}
        self.logger.info("irp-orca driver exited with %s", result.return_code)
