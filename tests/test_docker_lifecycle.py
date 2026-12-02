"""Opt-in tests against the actual sandbox image and Docker daemon."""

import asyncio
import os
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from product_agent.app import maintain
from product_agent.docker_backend import DockerLimits, DockerSandboxRunner, tar_of


def docker(*args):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False, timeout=30
    )


@pytest.mark.skipif(os.environ.get("PRODUCT_AGENT_TEST_DOCKER") != "1", reason="needs Docker image")
def test_real_sandbox_isolation_and_automatic_cleanup():
    runner = DockerSandboxRunner(
        image="product-agent-sandbox:local",
        limits=DockerLimits(vcpus=1, mem_gib=1, pids=64, shm_gib=1),
        prefix=f"product-agent-test-{uuid4().hex[:10]}",
        idle_ttl_seconds=2,
        retention_seconds=3,
    )
    active, idle = "employee-one-session", "employee-two-session"
    active_container, active_volume = runner.names_for(active)
    idle_container, idle_volume = runner.names_for(idle)
    protected = {active_container}
    service = SimpleNamespace(
        runtime=SimpleNamespace(runner=runner, available=True),
        is_sandbox_busy=protected.__contains__,
    )

    async def wait_for(check, timeout=20):
        async with asyncio.timeout(timeout):
            while not await asyncio.to_thread(check):
                await asyncio.sleep(0.25)

    async def scenario():
        assert runner.available()[0]
        assert active_container != idle_container and active_volume != idle_volume
        assert runner.exec(active, "id -u").output.strip() == "1000"
        runner.put_archive(
            active,
            tar_of(
                [
                    (
                        "/workspace/skills/qaprobe.py",
                        b"open('/workspace/projects/qa.txt','w').write('from sandbox')",
                    ),
                ]
            ),
            root=True,
        )
        assert runner.exec(active, "python /workspace/skills/qaprobe.py").exit_code == 0
        assert runner.get_file(active, "/workspace/projects/qa.txt") == b"from sandbox"
        assert runner.get_file(idle, "/workspace/projects/qa.txt") is None
        assert (
            docker("inspect", "-f", "{{.HostConfig.NetworkMode}}", active_container).stdout.strip()
            == "none"
        )

        upkeep = asyncio.create_task(maintain(service, 1))
        try:
            await wait_for(
                lambda: (
                    docker("inspect", "-f", "{{.State.Status}}", idle_container).stdout.strip()
                    == "exited"
                )
            )
            assert docker("volume", "inspect", idle_volume).returncode == 0
            assert (
                docker("inspect", "-f", "{{.State.Status}}", active_container).stdout.strip()
                == "running"
            )
            await wait_for(lambda: docker("volume", "inspect", idle_volume).returncode != 0)
            assert docker("container", "inspect", idle_container).returncode != 0
            assert docker("volume", "inspect", active_volume).returncode == 0
            protected.clear()
            await wait_for(lambda: docker("volume", "inspect", active_volume).returncode != 0)
            assert docker("container", "inspect", active_container).returncode != 0
            assert runner.exec(idle, "id -u").output.strip() == "1000"
            assert runner.get_file(idle, "/workspace/projects/qa.txt") is None
        finally:
            upkeep.cancel()
            await asyncio.gather(upkeep, return_exceptions=True)

    try:
        asyncio.run(scenario())
    finally:
        for name in (active_container, idle_container):
            docker("container", "rm", "-f", name)
        for name in (active_volume, idle_volume):
            docker("volume", "rm", name)
