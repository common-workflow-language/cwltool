from typing import Any

from cwltool.docker import DockerCommandLineJob


def test_docker_append_volume_read_only(mocker: Any) -> None:
    mocker.patch("os.mkdir")
    characters = ":,\"'"
    args = DockerCommandLineJob._volume_arguments("/source" + characters, "/target" + characters)
    assert args == [
        "--mount=type=bind," '"source=/source:,""\'",' '"target=/target:,""\'",' "readonly",
    ]


def test_docker_append_volume_read_write(mocker: Any) -> None:
    mocker.patch("os.mkdir")
    characters = ":,\"'"
    args = DockerCommandLineJob._volume_arguments(
        "/source" + characters, "/target" + characters, True
    )
    assert args == [
        "--mount=type=bind," '"source=/source:,""\'",' '"target=/target:,""\'"',
    ]
