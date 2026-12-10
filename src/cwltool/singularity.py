"""Support for executing Docker format containers using Singularity {2,3}.x or Apptainer 1.x."""

import csv
import copy
import functools
import hashlib
import json
import logging
import os
import os.path
import re
import shutil
import sys
import threading
from collections.abc import Callable, MutableMapping, MutableSequence
from io import StringIO  # pylint: disable=redefined-builtin
from pathlib import Path
from subprocess import check_call, check_output, run  # nosec
from typing import Sequence, cast

from cwl_utils.image_puller import SingularityImagePuller
from cwl_utils.types import CWLDirectoryType, CWLFileType, CWLObjectType
from mypy_extensions import mypyc_attr
from packaging.version import Version
from schema_salad.sourceline import SourceLine
from schema_salad.utils import json_dumps

from .builder import Builder
from .context import RuntimeContext
from .docker import DockerCommandLineJob
from .errors import WorkflowException
from .job import ContainerCommandLineJob
from .loghandler import _logger
from .pathmapper import MapperEnt, PathMapper
from .process import stage_files
from .singularity_utils import singularity_supports_userns
from .utils import create_tmp_dir, ensure_non_writable, ensure_writable

# Cached version number of singularity
# This is a list containing major and minor versions as integer.
# (The number of minor version digits can vary among different distributions,
#  therefore we need a list here.)
_SINGULARITY_VERSION: Version | None = None
# Cached flavor / distribution of singularity
# Can be singularity, singularity-ce or apptainer
_SINGULARITY_FLAVOR: str = ""


_IMAGES: dict[str, str] = {}
_IMAGES_LOCK = threading.Lock()


def get_version() -> tuple[Version, str]:
    """
    Parse the output of 'singularity --version' to determine the flavor and version.

    Both pieces of information will be cached.

    :returns: A tuple containing:
              - A parsed Version object.
              - A string with the name of the singularity flavor.
    """
    global _SINGULARITY_VERSION  # pylint: disable=global-statement
    global _SINGULARITY_FLAVOR  # pylint: disable=global-statement
    if _SINGULARITY_VERSION is None:
        version_output = check_output(["singularity", "--version"], text=True).strip()  # nosec

        version_match = re.match(r"(.+) version ([0-9\.]+)", version_output)
        if version_match is None:
            raise RuntimeError("Output of 'singularity --version' not recognized.")

        version_string = version_match.group(2)
        _SINGULARITY_VERSION = Version(version_string)
        _SINGULARITY_FLAVOR = version_match.group(1)

        _logger.debug(f"Singularity version: {version_string}" " ({_SINGULARITY_FLAVOR}.")
    return (_SINGULARITY_VERSION, _SINGULARITY_FLAVOR)


def is_apptainer_1_or_newer() -> bool:
    """
    Check if apptainer singularity distribution is version 1.0 or higher.

    Apptainer v1.0.0 is compatible with SingularityCE 3.9.5.
    See: https://github.com/apptainer/apptainer/releases
    """
    version, flavor = get_version()
    if flavor != "apptainer":
        return False
    return version >= Version("1")


def is_apptainer_1_1_or_newer() -> bool:
    """Check if apptainer singularity distribution is version 1.1 or higher."""
    version, flavor = get_version()
    if flavor != "apptainer":
        return False
    return version >= Version("1.1")


def is_version_2_6() -> bool:
    """
    Check if this singularity version is exactly version 2.6.

    Also returns False if the flavor is not singularity or singularity-ce.
    """
    version, flavor = get_version()
    if flavor not in ("singularity", "singularity-ce"):
        return False
    return version >= Version("2.6") and version < Version("2.7")


def is_version_3_or_newer() -> bool:
    """Check if this version is singularity version 3 or newer or equivalent."""
    if is_apptainer_1_or_newer():
        return True  # this is equivalent to singularity-ce > 3.9.5
    version, flavor = get_version()
    if flavor == "apptainer":
        return False
    return version >= Version("3")


def is_version_3_1_or_newer() -> bool:
    """Check if this version is singularity version 3.1 or newer or equivalent."""
    if is_apptainer_1_or_newer():
        return True  # this is equivalent to singularity-ce > 3.9.5
    version, flavor = get_version()
    if flavor == "apptainer":
        return False
    return version >= Version("3.1")


def is_version_3_4_or_newer() -> bool:
    """Detect if Singularity v3.4+ is available."""
    if is_apptainer_1_or_newer():
        return True  # this is equivalent to singularity-ce > 3.9.5
    version, flavor = get_version()
    if flavor == "apptainer":
        return False
    return version >= Version("3.4")


def is_version_3_9_or_newer() -> bool:
    """Detect if Singularity v3.9+ is available."""
    if is_apptainer_1_or_newer():
        return True  # this is equivalent to singularity-ce > 3.9.5
    version, flavor = get_version()
    if flavor == "apptainer":
        return False
    return version >= Version("3.9")


def is_version_3_10_or_newer() -> bool:
    """Detect if Singularity v3.10+ is available."""
    version, flavor = get_version()
    if flavor not in ("singularity", "singularity-ce"):
        return False
    return version >= Version("3.10")


@mypyc_attr(allow_interpreted_subclasses=True)
def _inspect_singularity_sandbox_image(path: str) -> bool:
    """Inspect singularity sandbox image to be sure it is not an empty directory."""
    cmd = [
        "singularity",
        "inspect",
        "--json",
        path,
    ]
    try:
        result = run(cmd, capture_output=True, text=True)  # nosec
    except Exception:
        return False

    if result.returncode == 0:
        try:
            output = json.loads(result.stdout)
        except json.JSONDecodeError:
            return False
        if output.get("data", {}).get("attributes", {}):
            return True
    return False


class SingularityCommandLineJob(ContainerCommandLineJob):
    def __init__(
        self,
        builder: Builder,
        joborder: CWLObjectType,
        make_path_mapper: Callable[
            [MutableSequence[CWLFileType | CWLDirectoryType], str, RuntimeContext, bool], PathMapper
        ],
        requirements: list[CWLObjectType],
        hints: list[CWLObjectType],
        name: str,
    ) -> None:
        """Builder for invoking the Singularty software container engine."""
        super().__init__(builder, joborder, make_path_mapper, requirements, hints, name)

    @staticmethod
    def get_image(
        dockerRequirement: dict[str, str],
        pull_image: bool,
        tmp_outdir_prefix: str,
        force_pull: bool = False,
        sandbox_base_path: str | None = None,
    ) -> bool:
        """
        Acquire the software container image in the specified dockerRequirement.

        Uses Singularity and returns the success as a bool. Updates the
        provided dockerRequirement with the specific dockerImageId to the full
        path of the local image, if found.
        """

        # We set this True when we find the image, so we can stop looking.
        found = False

        cache_folder = None
        debug = _logger.isEnabledFor(logging.DEBUG)

        with _IMAGES_LOCK:
            if "dockerImageId" in dockerRequirement:
                d_image_id = dockerRequirement["dockerImageId"]
                if d_image_id in _IMAGES:
                    if (resolved_image_id := _IMAGES[d_image_id]) != d_image_id:
                        dockerRequirement["dockerImageId"] = resolved_image_id
                    return True
                if d_image_id.startswith("/"):
                    _logger.info(
                        SourceLine(dockerRequirement, "dockerImageId").makeError(
                            f"Non-portable: using an absolute file path in a 'dockerImageId': {d_image_id}"
                        )
                    )

        # Get a clone we own, in case we're running multiple times on one
        # input. In that case we'll just clobber each other at the end.
        docker_req = copy.deepcopy(dockerRequirement)

        # Work out all the cache paths.

        # cache_folder AKA CWL_SINGULARITY_CACHE is used for normal pulled images and dockerFile images.
        # See
        # https://github.com/common-workflow-language/cwltool/blob/b4c828cac04f3de6cc240bb6d927a63b91436c87/cwltool/argparser.py#L67
        if "CWL_SINGULARITY_CACHE" in os.environ:
            cache_folder = os.environ["CWL_SINGULARITY_CACHE"]
        elif is_version_2_6() and "SINGULARITY_PULLFOLDER" in os.environ:
            cache_folder = os.environ["SINGULARITY_PULLFOLDER"]

        # image_base_path AKA CWL_SINGULARITY_IMAGES is used for sandbox images and a prefix for
        # dockerPull when it is a path. See
        # https://github.com/common-workflow-language/cwltool/blob/b4c828cac04f3de6cc240bb6d927a63b91436c87/cwltool/argparser.py#L559
        if os.environ.get("CWL_SINGULARITY_IMAGES", None):
            image_base_path = os.environ["CWL_SINGULARITY_IMAGES"]
        else:
            image_base_path = cache_folder if cache_folder else ""

        if not sandbox_base_path:
            sandbox_base_path = os.path.abspath(image_base_path)
        else:
            sandbox_base_path = os.path.abspath(sandbox_base_path)

        # Work out what primary name the image should go by, and if it might
        # really be a sandbox.
        might_be_sandbox = False
        if "dockerImageId" in docker_req:
            req = docker_req["dockerImageId"]
            might_be_sandbox = True
        elif "dockerPull" in docker_req:
            req = docker_req["dockerPull"]
            match = re.search(pattern=r"([a-z]*://)", string=req)
            if match:
                if match.group(1) != "docker://":
                    # The README says this "works with Docker images only"
                    raise SourceLine(docker_req, "dockerPull", WorkflowException, debug).makeError(
                        "dockerPull with protocols other than docker:// is not currently supported."
                    )
                # Trim off the protocol to get the image name
                req = req.split("://", 1)[1]
                # It can't be a sandbox
            else:
                might_be_sandbox = True
        elif "dockerFile" in docker_req:
            req = hashlib.md5(  # nosec
                json_dumps(dockerRequirement, separators=(",", ":"), sort_keys=True).encode("utf-8")
            ).hexdigest()
        elif "dockerLoad" in docker_req:
            if not is_version_3_1_or_newer():
                raise SourceLine(docker_req, "dockerLoad", WorkflowException, debug).makeError(
                    "dockerLoad is not currently supported when using the "
                    "Singularity runtime (version less than 3.1) for Docker containers."
                )
            req = docker_req["dockerLoad"]
        elif "dockerImport" in docker_req:
            raise SourceLine(docker_req, "dockerImport", WorkflowException, debug).makeError(
                "dockerImport is not currently supported when using the "
                "Singularity runtime for Docker containers."
            )
        else:
            raise SourceLine(docker_req, "dockerImageId", WorkflowException, debug).makeError(
                "dockerImageId is missing and no way to find the image is provided."
            )

        is_sandbox = False
        if might_be_sandbox:
            # See if we've been pointed directly to a sandbox. If so, we will
            # need to skip anything to do with SIF files.
            sandbox_image_path = os.path.join(sandbox_base_path, req)
            if os.path.isdir(sandbox_image_path) and _inspect_singularity_sandbox_image(
                sandbox_image_path
            ):
                _logger.info(
                    "Using local Singularity sandbox image found in %s",
                    sandbox_image_path,
                )
                docker_req["dockerImageId"] = sandbox_image_path
                found = True
                is_sandbox = True

        if (
            not found
            and "dockerImageId" in docker_req
            and os.path.isfile(docker_req["dockerImageId"])
        ):
            # We have been pointed directly to an image file already.
            found = True

        # We might be pointed directly at an image but still need to force-pull
        # over it.

        if (
            not found
            and ("dockerImageId" in docker_req or "dockerPull" in docker_req)
            and ":" not in req
        ):
            # If we don't have a tag but are a Docker image name, we need a :latest tag.
            req = req + ":latest"

        # Make a SingularityImagePuller that can pull and look for images.
        puller = SingularityImagePuller(req, cache_folder or os.getcwd(), "singularity", force_pull)

        if not found:
            # If we aren't pointed directly at a path, we know the path to use.
            # It's definitely going to end up here, if we can get it at all.
            docker_req["dockerImageId"] = str(puller.find_destination_path())

            # But it might need to collect it from any of these places,
            # recursively.
            search_paths = [Path(os.getcwd())]
            if "CWL_SINGULARITY_CACHE" in os.environ:
                search_paths.append(Path(os.environ["CWL_SINGULARITY_CACHE"]))
            if is_version_2_6() and "SINGULARITY_PULLFOLDER" in os.environ:
                search_paths.append(Path(os.environ["SINGULARITY_PULLFOLDER"]))

            if puller.save_docker_image_from_cache(Path(docker_req["dockerImageId"]), search_paths):
                # We can put it there from the cache.
                found = True

        if not found and "dockerFile" in docker_req:
            # We need to build from a Dockerfile.

            if cache_folder is None:  # if environment variables were not set
                cache_folder = create_tmp_dir(tmp_outdir_prefix)

            absolute_path = os.path.abspath(cache_folder)

            # Imported here rather than at module level: spython is only needed when
            # actually building a Singularity image from a Dockerfile, not merely to
            # import this module (e.g. during --validate, which never reaches this code).
            from spython.main import Client
            from spython.main.parse.parsers.docker import DockerParser
            from spython.main.parse.writers.singularity import SingularityWriter

            dockerfile_path = os.path.join(absolute_path, "Dockerfile")
            singularityfile_path = dockerfile_path + ".def"
            with open(dockerfile_path, "w") as dfile:
                dfile.write(docker_req["dockerFile"])

            docker_recipe = DockerParser(dockerfile_path).parse()
            docker_recipe["spython-base"].entrypoint = ""
            singularityfile = SingularityWriter(docker_recipe).convert()
            with open(singularityfile_path, "w") as file:
                file.write(singularityfile)

            # if you do not set APPTAINER_TMPDIR will crash
            # WARNING: 'nodev' mount option set on /tmp, it could be a
            #          source of failure during build process
            # FATAL:   Unable to create build: 'noexec' mount option set on
            #          /tmp, temporary root filesystem won't be usable at this location
            os.environ["APPTAINER_TMPDIR"] = absolute_path
            singularity_options = ["--fakeroot"] if not shutil.which("proot") else []
            # This is likely to fail if we aren't able to use fakeroot and
            # don't have proot and a new enough Singularity to use proot.
            # TODO: How do we actually get the build output to be visible?
            result: str | None = Client.build(
                recipe=singularityfile_path,
                build_folder=absolute_path,
                image=docker_req["dockerImageId"],
                sudo=False,
                options=singularity_options,
            )
            if result is None:
                # The build failed
                _logger.warning("Singularity failed to build %s", singularityfile_path)
            else:
                found = True

        if not is_sandbox and (force_pull or not found) and pull_image:
            # We need to fill in the image file
            if "dockerPull" in docker_req:
                # We have something we can pull, and we have a puller to do it with
                puller.save_docker_image()
                # If this doesn't throw, it worked.
                found = True
            elif "dockerLoad" in docker_req:
                # Other sources we have to handle ourselves.
                if is_version_3_1_or_newer():
                    cmd = [
                        "singularity",
                        "build",
                        docker_req["dockerImageId"],
                        "docker-archive://{}".format(docker_req["dockerLoad"]),
                    ]
                    _logger.info(str(cmd))
                    check_call(cmd, stdout=sys.stderr)  # nosec
                    found = True
                else:
                    raise SourceLine(docker_req, "dockerLoad", WorkflowException, debug).makeError(
                        "dockerLoad is not currently supported when using the "
                        "Singularity runtime (version less than 3.1) for Docker containers."
                    )
            elif "dockerImport" in docker_req:
                raise SourceLine(docker_req, "dockerImport", WorkflowException, debug).makeError(
                    "dockerImport is not currently supported when using the "
                    "Singularity runtime for Docker containers."
                )

        if found:
            with _IMAGES_LOCK:
                if "dockerImageId" in dockerRequirement:
                    _IMAGES[dockerRequirement["dockerImageId"]] = docker_req["dockerImageId"]
                dockerRequirement.clear()
                dockerRequirement |= docker_req
                if "dockerImageId" in docker_req:
                    _IMAGES[docker_req["dockerImageId"]] = docker_req["dockerImageId"]
        return found

    def get_from_requirements(
        self,
        r: CWLObjectType,
        pull_image: bool,
        force_pull: bool,
        tmp_outdir_prefix: str,
        image_base_path: str | None = None,
    ) -> str | None:
        """
        Return the filename of the Singularity image.

        (e.g. hello-world-latest.{img,sif}).
        """
        if not bool(shutil.which("singularity")):
            raise WorkflowException("singularity executable is not available")

        if not self.get_image(
            cast(dict[str, str], r),
            pull_image,
            tmp_outdir_prefix,
            force_pull,
            sandbox_base_path=image_base_path,
        ):
            raise WorkflowException(f"Container image not found for {r}")

        return os.path.abspath(cast(str, r["dockerImageId"]))

    @staticmethod
    def _volume_arguments(source: str, target: str, writable: bool = False) -> Sequence[str]:
        """
        Get arguments for mounting something in the container.

        The mounted thing is required to exist before the container is started.
        """
        
        if is_version_3_9_or_newer():
            # We can use the same format as Docker
            # TODO: If Docker didn't check for Docker Machine mountability, we
            # could call into its implementation.
            options = [
                "type=bind",
                "source=" + source,
                "target=" + target,
            ]
            if not writable:
                options.append("readonly")
            output = StringIO()
            csv.writer(output).writerow(options)
            mount_arg = output.getvalue().strip()
            return [f"--mount={mount_arg}"]
        else:
            # We need to use the Singularity-specific syntax.
            parts = ["--bind"]
            # Mounts are writable by default, so 'rw' is optional and not
            # supported (due to a bug) in some 3.6 series releases.
            vol = f"{source}:{target}"
            if not writable:
                vol += ":ro"
            parts.append(vol)

            return parts
    
    def _required_env(self) -> dict[str, str]:
        return {
            "TMPDIR": self.CONTAINER_TMPDIR,
            "HOME": self.builder.outdir,
        }

    def create_runtime(
        self, container_id: str, env: MutableMapping[str, str], runtime_context: RuntimeContext
    ) -> tuple[Sequence[str], str | None]:
        """Return the Singularity runtime list of commands and options."""
        any_path_okay = self.builder.get_requirement("DockerRequirement")[1] or False

        runtime = [
            "singularity",
            "--quiet",
            "run" if (is_apptainer_1_1_or_newer() or is_version_3_10_or_newer()) else "exec",
            "--contain",
            "--ipc",
            "--cleanenv",
        ]
        if is_apptainer_1_1_or_newer() or is_version_3_10_or_newer():
            runtime.append("--no-eval")

        if singularity_supports_userns():
            runtime.append("--userns")
        else:
            runtime.append("--pid")

        mounts = ContainerCommandLineJob.MountPlan()

        container_HOME: str | None = None
        if is_version_3_1_or_newer():
            # Remove HOME, as passed in a special way (restore it below)
            container_HOME = self.environment.pop("HOME")
            runtime.append("--home")
            runtime.append(
                "{}:{}".format(
                    os.path.realpath(self.outdir),
                    container_HOME,
                )
            )
        else:
            mounts.add(
                os.path.realpath(self.outdir),
                self.environment["HOME"],
                writable=True,
            )

        mounts.add(
            os.path.realpath(self.tmpdir), self.CONTAINER_TMPDIR, writable=True
        )

        temp_path_factory = functools.partial(self.make_temp_path_for, runtime_context.tmpdir_prefix)
        
        stage_files(
            self.pathmapper,
            mounts.add,
            secret_store=runtime_context.secret_store,
            temp_resolved_for_target=temp_path_factory,
        )
        if self.generatemapper is not None:
            stage_files(
                self.generatemapper,
                mounts.add,
                secret_store=runtime_context.secret_store,
                temp_resolved_for_target=temp_path_factory,
                require_in = None if any_path_okay else self.builder.outdir, 
            )

        # TODO: Deduplicate (and link?) mounts where we mounted from a temp
        # directory but actaully the enclosing tempdir is already mounted.

        # TODO: Figure out if we're actually Singularity <3.4, and if so sopy
        # things to work around the lack of overlapping mounts. 

        # TODO: Condense mounts to a reasonable number, copying things or
        # mounting parents and linking as needed.

        for mount in mounts:
            # Serialize all the mounts to command-line arguments
            runtime.extend(self._volume_arguments(mount.outside, mount.inside, mount.writable))

        runtime.append("--pwd")
        runtime.append(self.builder.outdir)

        if self.networkaccess:
            if runtime_context.custom_net:
                runtime.extend(["--net", "--network", runtime_context.custom_net])
        else:
            if not runtime_context.no_net:
                runtime.extend(["--net", "--network", "none"])

        if self.builder.resources.get("cudaDeviceCount"):
            runtime.append("--nv")

        for name, value in self.environment.items():
            env[f"SINGULARITYENV_{name}"] = str(value)

        if container_HOME:
            # Restore HOME if we removed it above.
            self.environment["HOME"] = container_HOME

        runtime.append(container_id)

        return (runtime, None)
