"""Classes and methods relevant for all CWL Process types."""

import abc
import copy
import functools
import hashlib
import json
import logging
import math
import os
import shutil
import stat
import textwrap
import urllib.parse
import uuid
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    MutableSequence,
    Sequence,
    Sized,
)
from pathlib import Path
from importlib.resources import files
from os import scandir
from typing import TYPE_CHECKING, Any, Optional, Union, cast

from cwl_utils import expression
from cwl_utils.types import (
    CWLDirectoryType,
    CWLFileType,
    CWLObjectType,
    CWLOutputType,
    is_directory,
    is_file,
    is_file_or_directory,
)
from mypy_extensions import mypyc_attr
from rdflib import Graph
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from schema_salad.avro.schema import (
    Names,
    Schema,
    SchemaParseException,
    make_avsc_object,
)
from schema_salad.exceptions import ValidationException
from schema_salad.ref_resolver import Loader, file_uri, uri_file_path
from schema_salad.schema import load_schema, make_avro_schema, make_valid_avro
from schema_salad.sourceline import SourceLine, strip_dup_lineno
from schema_salad.utils import convert_to_dict
from schema_salad.validate import avro_type_name, validate_ex

from .builder import INPUT_OBJ_VOCAB, Builder
from .context import LoadingContext, RuntimeContext, getdefault
from .errors import UnsupportedRequirement, WorkflowException
from .loghandler import _logger
from .mpi import MPIRequirementName
from .pathmapper import MapperEnt, PathMapper
from .secrets import SecretStore
from .stdfsaccess import StdFsAccess
from .update import INTERNAL_VERSION, ORDERED_VERSIONS, ORIGINAL_CWLVERSION
from .utils import (
    HasReqsHints,
    JobsGeneratorType,
    LoadListingType,
    OutputCallbackType,
    adjustDirObjs,
    aslist,
    cmp_like_py2,
    ensure_non_writable,
    ensure_writable,
    get_listing,
    normalizeFilesDirs,
    path_to_loc,
    random_outdir,
    visit_directories,
    visit_files,
    visit_files_directories,
)
from .validate_js import validate_js_expressions

if TYPE_CHECKING:
    from .cwlprov.provenance_profile import ProvenanceProfile


class LogAsDebugFilter(logging.Filter):
    def __init__(self, name: str, parent: logging.Logger) -> None:
        """Initialize."""
        name = str(name)
        super().__init__(name)
        self.parent = parent

    def filter(self, record: logging.LogRecord) -> bool:
        return self.parent.isEnabledFor(logging.DEBUG)


_logger_validation_warnings = logging.getLogger("cwltool.validation_warnings")
_logger_validation_warnings.setLevel(_logger.getEffectiveLevel())
_logger_validation_warnings.addFilter(LogAsDebugFilter("cwltool.validation_warnings", _logger))

supportedProcessRequirements = [
    "DockerRequirement",
    "SchemaDefRequirement",
    "EnvVarRequirement",
    "ScatterFeatureRequirement",
    "SubworkflowFeatureRequirement",
    "MultipleInputFeatureRequirement",
    "InlineJavascriptRequirement",
    "ShellCommandRequirement",
    "StepInputExpressionRequirement",
    "ResourceRequirement",
    "InitialWorkDirRequirement",
    "ToolTimeLimit",
    "WorkReuse",
    "NetworkAccess",
    "InplaceUpdateRequirement",
    "LoadListingRequirement",
    MPIRequirementName,
    "http://commonwl.org/cwltool#TimeLimit",
    "http://commonwl.org/cwltool#WorkReuse",
    "http://commonwl.org/cwltool#NetworkAccess",
    "http://commonwl.org/cwltool#LoadListingRequirement",
    "http://commonwl.org/cwltool#InplaceUpdateRequirement",
    "http://commonwl.org/cwltool#CUDARequirement",
    "http://commonwl.org/cwltool#ShmSize",
]

cwl_files = (
    "Base.yml",
    "Workflow.yml",
    "CommandLineTool.yml",
    "CommonWorkflowLanguage.yml",
    "Process.yml",
    "Operation.yml",
    "concepts.md",
    "contrib.md",
    "intro.md",
    "invocation.md",
)

salad_files = (
    "metaschema.yml",
    "metaschema_base.yml",
    "salad.md",
    "field_name.yml",
    "import_include.md",
    "link_res.yml",
    "ident_res.yml",
    "vocab_res.yml",
    "vocab_res.yml",
    "field_name_schema.yml",
    "field_name_src.yml",
    "field_name_proc.yml",
    "ident_res_schema.yml",
    "ident_res_src.yml",
    "ident_res_proc.yml",
    "link_res_schema.yml",
    "link_res_src.yml",
    "link_res_proc.yml",
    "vocab_res_schema.yml",
    "vocab_res_src.yml",
    "vocab_res_proc.yml",
)

SCHEMA_CACHE: dict[str, tuple[Loader, Names | SchemaParseException, CWLObjectType, Loader]] = {}
SCHEMA_FILE: CWLObjectType | None = None
SCHEMA_DIR: CWLObjectType | None = None
SCHEMA_ANY: CWLObjectType | None = None

custom_schemas: dict[str, tuple[str, str]] = {}


def use_standard_schema(version: str) -> None:
    if version in custom_schemas:
        del custom_schemas[version]
    if version in SCHEMA_CACHE:
        del SCHEMA_CACHE[version]


def use_custom_schema(version: str, name: str, text: str) -> None:
    custom_schemas[version] = (name, text)
    if version in SCHEMA_CACHE:
        del SCHEMA_CACHE[version]


def get_schema(
    version: str,
) -> tuple[Loader, Names | SchemaParseException, CWLObjectType, Loader]:
    if version in SCHEMA_CACHE:
        return SCHEMA_CACHE[version]

    cache: dict[str, str | Graph | bool] = {}
    version = version.split("#")[-1]
    if ".dev" in version:
        version = ".".join(version.split(".")[:-1])
    for f in cwl_files:
        try:
            res = files("cwltool").joinpath(f"schemas/{version}/{f}")
            cache["https://w3id.org/cwl/" + f] = res.read_text("UTF-8")
        except OSError:
            pass

    for f in salad_files:
        try:
            res = files("cwltool").joinpath(
                f"schemas/{version}/salad/schema_salad/metaschema/{f}",
            )
            cache["https://w3id.org/cwl/salad/schema_salad/metaschema/" + f] = res.read_text(
                "UTF-8"
            )
        except OSError:
            pass

    if version in custom_schemas:
        cache[custom_schemas[version][0]] = custom_schemas[version][1]
        SCHEMA_CACHE[version] = load_schema(custom_schemas[version][0], cache=cache)
    else:
        SCHEMA_CACHE[version] = load_schema(
            "https://w3id.org/cwl/CommonWorkflowLanguage.yml", cache=cache
        )

    return SCHEMA_CACHE[version]


def shortname(inputid: str) -> str:
    d = urllib.parse.urlparse(inputid)
    if d.fragment:
        return d.fragment.split("/")[-1]
    return d.path.split("/")[-1]

def stage_files(
    pathmapper: PathMapper,
    stage_func: Callable[[str, str, bool], None] | None = None,
    ignore_writable: bool = False,
    recursive: bool = False,
    secret_store: SecretStore | None = None,
    fix_conflicts: bool = False, 
    temp_resolved_for_target: Callable[[str], str] = lambda x: x,
    in_place_update: bool = False,
    require_in: str | None = None,
) -> None:
    """
    Link or copy files to their targets. Create them as needed.

    Stage PathMapper File and Directory entry targets, pointing to PathMapper
    entry resolved values, for the PathMapper's items.

    Responsible for creating writable copies for WritableFile and
    WritableDirectory, and creating files for CreateFile and
    CreateWritableFile.

    :param stage_func: Function to call to stage a resolved path to a target
        path, with a writability flag. Responsible for ensuring any necessary
        levels of directories are created to hold the target path. If not
        provided, symlinks are created at the target paths on the current
        filesystem.

    :param ignore_writable: If set, do not operate on files or directories that
        would be writeable.

    :param recursive: If set, process children of PathMapper entries. By
        default, the PathMapper is asked to exclude children.

    :param fix_conflicts: If set, fix target path collisions and update the
        PathMapper.

    :param temp_resolved_for_target: Function to get a resolved path to create
        a file or directory at for a given target path. The result will be
        updated into the PathMapper as the new resolved path. By default, the
        target path is used, on the current filesystem.

    :param in_place_update: If True use originals instead of writable copies
        for WritableFile and WritableDirectory.

    :param require_in: If set, raise an exception if anything would be staged
        to a target path outside the given path. The problem will be blamed on
        a lack of a DockerRequeirment.

    :raises WorkflowException: if there is a file staging conflict that is not
        fixed, or if a file would be staged to a target that is out of bounds.
    """

    _logger.debug("Staging files")

    def stage_symlink(resolved: str, target: str, _writable: bool) -> None:
        """
        Make a symlink at target that points to resolved.

        If the target and resolved paths are already the same, does nothing.

        Ignores writability flag.
        """
        if not os.path.exists(os.path.dirname(target)):
            os.makedirs(os.path.dirname(target))
            _logger.debug("Made directory: %s", os.path.dirname(target))
        if os.path.abspath(resolved) != os.path.abspath(target):
            os.symlink(resolved, target)
            _logger.debug("Made link: %s", target)

    if stage_func is None:
        # Default to symlinking
        stage_func = stage_symlink

    items = pathmapper.items() if recursive else pathmapper.items_exclude_children()
    targets: dict[str, MapperEnt] = {}
    for key, entry in list(items):
        if entry.type is None or "File" not in entry.type:
            continue
        if entry.target not in targets:
            targets[entry.target] = entry
        elif targets[entry.target].resolved != entry.resolved:
            if fix_conflicts:
                # find first key that does not clash with an existing entry in targets
                # start with entry.target + '_' + 2 and then keep incrementing
                # the number till there is no clash
                i = 2
                tgt = f"{entry.target}_{i}"
                while tgt in targets:
                    i += 1
                    tgt = f"{entry.target}_{i}"
                targets[tgt] = pathmapper.update(key, entry.resolved, tgt, entry.type, entry.staged)
            else:
                raise WorkflowException(
                    "File staging conflict, trying to stage both %s and %s to the same target %s"
                    % (targets[entry.target].resolved, entry.resolved, entry.target)
                )
    # refresh the items, since we may have updated the pathmapper due to file name clashes
    items = pathmapper.items() if recursive else pathmapper.items_exclude_children()
    for key, entry in list(items):
        _logger.debug("Path mapper entry: %s", entry)
        if not entry.staged:
            continue
        if require_in is not None and not Path(entry.target).is_relative_to(require_in):
            # TODO: Mention $(runtime.outdir) ? Find a way to get it from the
            # caller? Use a different error type and let the caller elaborate
            # it?
            raise WorkflowException(
                f"Cannot stage {entry.resolved} to {entry.target}, which is "
                f"outside of {require_in}. Consider adding a mandatory "
                f"DockerRequirement to allow staging at arbitrary paths."
            )
        match entry.type:
            case "File" | "Directory" if os.path.exists(entry.resolved):
                # Stage an existing file or directory.
                # TODO: This will cause trouble if there are simultaneous
                # read-only and read-write views of something.
                ensure_non_writable(entry.resolved)
                stage_func(entry.resolved, entry.target, False)
            case "Directory" if entry.resolved.startswith(
                "_:"
            ):
                # TODO: Do we really need to check for existence of the target directory already?
                
                # Create a directory
                copy_path = temp_resolved_for_target(entry.target)
                os.makedirs(copy_path)
                _logger.debug("Made directory: %s", copy_path)
                pathmapper.update(key, copy_path, entry.target, entry.type, entry.staged)
                stage_func(copy_path, entry.target, False)
            case "WritableFile" if not ignore_writable:
                if in_place_update:
                    # Stage directly
                    stage_func(entry.resolved, entry.target, True)
                else:
                    # Make a writable copy
                    copy_path = temp_resolved_for_target(entry.target)
                    shutil.copy(entry.resolved, copy_path)
                    _logger.debug("Copied file: %s", copy_path)
                    ensure_writable(copy_path)
                    pathmapper.update(key, copy_path, entry.target, entry.type, entry.staged)
                    stage_func(copy_path, entry.target, True)

            case "WritableDirectory" if not ignore_writable:
                if in_place_update:
                    # Stage directly
                    stage_func(entry.resolved, entry.target, True)
                else:
                    copy_path = temp_resolved_for_target(entry.target)
                    if entry.resolved.startswith("_:"):
                        # Make a writable directory from scratch
                        os.makedirs(copy_path)
                        _logger.debug("Made directory: %s", copy_path)
                    else:
                        # Make a writable copy
                        shutil.copytree(entry.resolved, copy_path)
                        _logger.debug("Copied directory: %s", copy_path)
                        ensure_writable(copy_path, include_root=True)
                    # Record update
                    pathmapper.update(key, copy_path, entry.target, entry.type, entry.staged)
                    # Stage
                    stage_func(copy_path, entry.target, True)
            case "CreateFile" | "CreateWritableFile" as etype:
                copy_path = temp_resolved_for_target(entry.target)
                with open(copy_path, "w") as new:
                    if secret_store is not None:
                        new.write(cast(str, secret_store.retrieve(entry.resolved)))
                    else:
                        new.write(entry.resolved)
                    _logger.debug("Made file: %s", copy_path)
                if etype == "CreateFile":
                    ensure_non_writable(copy_path)
                else:  # it is a "CreateWritableFile"
                    ensure_writable(copy_path)
                pathmapper.update(key, copy_path, entry.target, entry.type, entry.staged)
                stage_func(copy_path, entry.target, etype == "CreateWritableFile")


def relocateOutputs(
    outputObj: CWLObjectType,
    destination_path: str,
    source_directories: set[str],
    action: str,
    fs_access: StdFsAccess,
    compute_checksum: bool = True,
    path_mapper: type[PathMapper] = PathMapper,
) -> CWLObjectType:
    adjustDirObjs(outputObj, functools.partial(get_listing, fs_access, recursive=True))

    if action not in ("move", "copy"):
        return outputObj

    def _collectDirEntries(
        obj: CWLObjectType | MutableSequence[CWLObjectType] | CWLOutputType | None,
    ) -> Iterator[CWLFileType | CWLDirectoryType]:
        if isinstance(obj, Mapping):
            if is_file_or_directory(obj):
                yield obj
            else:
                for sub_obj in obj.values():
                    yield from _collectDirEntries(sub_obj)
        elif isinstance(obj, MutableSequence):
            for sub_obj in obj:
                yield from _collectDirEntries(sub_obj)

    def _relocate(src: str, dst: str, _writable: bool = False) -> None:
        """
        Relocate from src to dst.

        :param _writable: Whether the PathMapper asked for the result to be
            writable. Ignored.
        """
        src = fs_access.realpath(src)
        dst = fs_access.realpath(dst)

        if src == dst:
            return

        # If the source is not contained in source_directories we're not allowed to delete it
        src_can_deleted = any(os.path.commonprefix([p, src]) == p for p in source_directories)

        _action = "move" if action == "move" and src_can_deleted else "copy"

        if _action == "move":
            _logger.debug("Moving %s to %s", src, dst)
            if fs_access.isdir(src) and fs_access.isdir(dst):
                # merge directories
                for dir_entry in scandir(src):
                    _relocate(dir_entry.path, fs_access.join(dst, dir_entry.name))
            else:
                shutil.move(src, dst)

        elif _action == "copy":
            _logger.debug("Copying %s to %s", src, dst)
            if fs_access.isdir(src):
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                elif os.path.isfile(dst):
                    os.unlink(dst)
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)

    def _realpath(
        ob: CWLFileType | CWLDirectoryType,
    ) -> None:
        location = ob["location"]
        if location.startswith("file:"):
            ob["location"] = file_uri(os.path.realpath(uri_file_path(location)))
        elif location.startswith("/"):
            ob["location"] = os.path.realpath(location)
        elif not location.startswith("_:") and ":" in location:
            ob["location"] = file_uri(fs_access.realpath(location))

    outfiles = list(_collectDirEntries(outputObj))
    visit_files_directories(outfiles, _realpath)
    pm = path_mapper(outfiles, "", destination_path, separateDirs=False)
    stage_files(pm, stage_func=_relocate, fix_conflicts=True)

    def _check_adjust(a_file: CWLFileType | CWLDirectoryType) -> CWLFileType | CWLDirectoryType:
        a_file["location"] = file_uri(pm.mapper(a_file["location"])[1])
        if is_file(a_file) and "contents" in a_file:
            del a_file["contents"]
        return a_file

    visit_files_directories(outputObj, _check_adjust)

    if compute_checksum:
        visit_files(outputObj, functools.partial(compute_checksums, fs_access))
    return outputObj


def cleanIntermediate(output_dirs: Iterable[str]) -> None:
    for a in output_dirs:
        if os.path.exists(a):
            _logger.debug("Removing intermediate output directory %s", a)
            shutil.rmtree(a, True)


def add_sizes(fsaccess: StdFsAccess, obj: CWLObjectType) -> None:
    if "location" in obj:
        try:
            if "size" not in obj:
                obj["size"] = fsaccess.size(cast(str, obj["location"]))
        except OSError:
            pass
    elif "contents" in obj:
        obj["size"] = len(cast(Sized, obj["contents"]))
    return  # best effort


def fill_in_defaults(
    inputs: list[CWLObjectType],
    job: CWLObjectType,
    fsaccess: StdFsAccess,
) -> None:
    """
    For each missing input in the input object, copy over the default.

    :raises WorkflowException: if a required input parameter is missing
    """
    debug = _logger.isEnabledFor(logging.DEBUG)
    for e, inp in enumerate(inputs):
        with SourceLine(inputs, e, WorkflowException, debug):
            fieldname = shortname(cast(str, inp["id"]))
            if job.get(fieldname) is not None:
                pass
            elif job.get(fieldname) is None and "default" in inp:
                default = copy.deepcopy(inp["default"])
                visit_files_directories(default, path_to_loc)
                job[fieldname] = default
            elif job.get(fieldname) is None and "null" in aslist(inp["type"]):
                job[fieldname] = None
            else:
                raise WorkflowException(
                    "Missing required input parameter '%s'" % shortname(cast(str, inp["id"]))
                )


def avroize_type(
    field_type: CWLObjectType | MutableSequence[Any] | CWLOutputType | None,
    name_prefix: str = "",
) -> CWLObjectType | MutableSequence[Any] | CWLOutputType | None:
    """Add missing information to a type so that CWL types are valid."""
    match field_type:
        case MutableSequence():
            for i, field in enumerate(field_type):
                field_type[i] = avroize_type(field, name_prefix)
        case {"type": "enum" | "record" as f_type, **rest}:
            if "name" not in rest:
                cast(CWLObjectType, field_type)["name"] = name_prefix + str(uuid.uuid4())
            if f_type == "record":
                cast(CWLObjectType, field_type)["fields"] = avroize_type(
                    cast(MutableSequence[CWLOutputType], rest["fields"]), name_prefix
                )
        case {"type": "array", "items": items}:
            cast(CWLObjectType, field_type)["items"] = avroize_type(
                cast(MutableSequence[CWLOutputType], items), name_prefix
            )
        case {"type": f_type}:
            ff_type = cast(CWLObjectType | MutableSequence[Any] | CWLOutputType, f_type)
            cast(CWLObjectType, field_type)["type"] = avroize_type(ff_type, name_prefix)
        case "File":
            return "org.w3id.cwl.cwl.File"
        case "Directory":
            return "org.w3id.cwl.cwl.Directory"
    return field_type


def _type_contains_file(
    field_type: CWLObjectType | MutableSequence[Any] | CWLOutputType | None,
) -> bool:
    """Return True if a (possibly compound/nullable) parameter type includes a ``File``."""
    match field_type:
        case str() as type_str:
            # handle plain ("File"), namespaced ("...#File") and avro ("...cwl.File") forms
            return type_str.replace("#", ".").split(".")[-1] == "File"
        case MutableSequence() as field_seq:
            return any(_type_contains_file(entry) for entry in field_seq)
        case {"type": "array", "items": items}:
            # items may be a single type ("File") or a union list (["File", "Directory"])
            return _type_contains_file(cast(CWLOutputType, items))
        case {"type": "record", "fields": list() as fields}:
            return any(_type_contains_file(cast(CWLObjectType, fld).get("type")) for fld in fields)
    return False


def get_overrides(overrides: MutableSequence[CWLObjectType], toolid: str) -> CWLObjectType:
    """Combine overrides for the target tool ID."""
    req: CWLObjectType = {}
    if not isinstance(overrides, MutableSequence):
        raise ValidationException("Expected overrides to be a list, but was %s" % type(overrides))
    for ov in overrides:
        if ov["overrideTarget"] == toolid:
            req.update(ov)
    return req


_VAR_SPOOL_ERROR = textwrap.dedent("""
    Non-portable reference to /var/spool/cwl detected: '{}'.
    To fix, replace /var/spool/cwl with $(runtime.outdir) or add
    DockerRequirement to the 'requirements' section and declare
    'dockerOutputDirectory: /var/spool/cwl'.
    """)


def var_spool_cwl_detector(
    obj: CWLOutputType | None,
    item: Any | None = None,
    obj_key: Any | None = None,
) -> bool:
    """Detect any textual reference to /var/spool/cwl."""
    r = False
    match obj:
        case str(str_obj):
            if "var/spool/cwl" in str_obj and obj_key != "dockerOutputDirectory":
                _logger.warning(
                    SourceLine(item=item, key=obj_key, raise_type=str).makeError(
                        _VAR_SPOOL_ERROR.format(str_obj)
                    )
                )
                r = True
        case MutableMapping() as map_obj:
            for mkey, mvalue in map_obj.items():
                r = var_spool_cwl_detector(mvalue, map_obj, mkey) or r
        case MutableSequence() as seq_obj:
            for lkey, lvalue in enumerate(seq_obj):
                r = var_spool_cwl_detector(lvalue, seq_obj, lkey) or r
    return r


def eval_resource(builder: Builder, resource_req: str | int | float) -> str | int | float | None:
    """Evaluate any CWL expressions inside a ResourceRequirement."""
    if isinstance(resource_req, str) and expression.needs_parsing(resource_req):
        result = builder.do_eval(resource_req)
        match result:
            case float(f_result) if ORDERED_VERSIONS.index(
                builder.cwlVersion
            ) >= ORDERED_VERSIONS.index("v1.2.0-dev4"):
                return f_result
            case float():
                raise WorkflowException(
                    "Floats are not valid in resource requirement expressions prior "
                    f"to CWL v1.2: {resource_req} returned {result}."
                )
            case str() | int() | None:
                return result
            case _:
                raise WorkflowException(
                    f"Got incorrect return type {type(result)} from resource "
                    "expression evaluation of {resource_req}."
                )
    return resource_req


# Threshold where the "too many files" warning kicks in
FILE_COUNT_WARNING = 5000


@mypyc_attr(allow_interpreted_subclasses=True)
class Process(HasReqsHints, metaclass=abc.ABCMeta):
    """Abstract CWL Process."""

    def __init__(
        self,
        toolpath_object: CommentedMap,
        loadingContext: LoadingContext,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Build a Process object from the provided dictionary."""
        super().__init__(*args, **kwargs)
        self.metadata: CWLObjectType = getdefault(loadingContext.metadata, {})
        self.provenance_object: Optional["ProvenanceProfile"] = None
        self.parent_wf: Optional["ProvenanceProfile"] = None
        global SCHEMA_FILE, SCHEMA_DIR, SCHEMA_ANY  # pylint: disable=global-statement
        if SCHEMA_FILE is None or SCHEMA_ANY is None or SCHEMA_DIR is None:
            get_schema("v1.0")
            SCHEMA_ANY = cast(
                CWLObjectType,
                SCHEMA_CACHE["v1.0"][3].idx["https://w3id.org/cwl/salad#Any"],
            )
            SCHEMA_FILE = cast(
                CWLObjectType,
                SCHEMA_CACHE["v1.0"][3].idx["https://w3id.org/cwl/cwl#File"],
            )
            SCHEMA_DIR = cast(
                CWLObjectType,
                SCHEMA_CACHE["v1.0"][3].idx["https://w3id.org/cwl/cwl#Directory"],
            )

        self.names = make_avro_schema([SCHEMA_FILE, SCHEMA_DIR, SCHEMA_ANY], Loader({}))
        self.tool = toolpath_object
        debug = loadingContext.debug
        self.requirements = copy.deepcopy(getdefault(loadingContext.requirements, []))
        tool_requirements = self.tool.get("requirements", [])
        if tool_requirements is None:
            raise SourceLine(self.tool, "requirements", ValidationException, debug).makeError(
                "If 'requirements' is present then it must be a list "
                "or map/dictionary, not empty."
            )
        self.requirements.extend(tool_requirements)
        if "id" not in self.tool:
            self.tool["id"] = "_:" + str(uuid.uuid4())
        self.requirements.extend(
            cast(
                list[CWLObjectType],
                get_overrides(getdefault(loadingContext.overrides_list, []), self.tool["id"]).get(
                    "requirements", []
                ),
            )
        )
        self.hints = copy.deepcopy(getdefault(loadingContext.hints, []))
        tool_hints = self.tool.get("hints", [])
        if tool_hints is None:
            raise SourceLine(self.tool, "hints", ValidationException, debug).makeError(
                "If 'hints' is present then it must be a list " "or map/dictionary, not empty."
            )
        self.hints.extend(tool_hints)
        # Versions of requirements and hints which aren't mutated.
        self.original_requirements = copy.deepcopy(self.requirements)
        self.original_hints = copy.deepcopy(self.hints)
        self.doc_loader = loadingContext.loader
        self.doc_schema = loadingContext.avsc_names

        self.formatgraph: Graph | None = None
        if self.doc_loader is not None:
            self.formatgraph = self.doc_loader.graph

        self.checkRequirements(self.tool, supportedProcessRequirements)
        self.validate_hints(
            cast(Names, loadingContext.avsc_names),
            self.tool.get("hints", []),
            strict=getdefault(loadingContext.strict, False),
        )

        self.schemaDefs: MutableMapping[str, CWLObjectType] = {}

        sd, _ = self.get_requirement("SchemaDefRequirement")

        if sd is not None:
            sdtypes = copy.deepcopy(cast(MutableSequence[CWLObjectType], sd["types"]))
            avroize_type(cast(MutableSequence[CWLOutputType], sdtypes))
            av = make_valid_avro(
                sdtypes,
                {cast(str, t["name"]): cast(dict[str, Any], t) for t in sdtypes},
                set(),
                vocab=INPUT_OBJ_VOCAB,
            )
            for i in av:
                self.schemaDefs[i["name"]] = i  # type: ignore
            make_avsc_object(convert_to_dict(av), self.names)

        # Build record schema from inputs
        self.inputs_record_schema: CWLObjectType = {
            "name": "input_record_schema",
            "type": "record",
            "fields": [],
        }
        self.outputs_record_schema: CWLObjectType = {
            "name": "outputs_record_schema",
            "type": "record",
            "fields": [],
        }

        for key in ("inputs", "outputs"):
            for i in self.tool[key]:
                c = copy.deepcopy(i)
                c["name"] = shortname(c["id"])
                del c["id"]

                if "type" not in c:
                    raise ValidationException("Missing 'type' in parameter '{}'".format(c["name"]))

                if "default" in c and "null" not in aslist(c["type"]):
                    nullable = ["null"]
                    nullable.extend(aslist(c["type"]))
                    c["type"] = nullable
                else:
                    c["type"] = c["type"]

                if "format" in c and not _type_contains_file(c["type"]):
                    _logger.warning(
                        SourceLine(i, "format", str).makeError(
                            "'format' is only valid for 'File' type parameters, but "
                            "'%s' is not a File; the 'format' field will be ignored." % c["name"]
                        )
                    )

                c["type"] = avroize_type(c["type"], c["name"])
                if key == "inputs":
                    cast(list[CWLObjectType], self.inputs_record_schema["fields"]).append(c)
                elif key == "outputs":
                    cast(list[CWLObjectType], self.outputs_record_schema["fields"]).append(c)

        with SourceLine(toolpath_object, "inputs", ValidationException, debug):
            self.inputs_record_schema = cast(
                CWLObjectType,
                make_valid_avro(self.inputs_record_schema, {}, set()),
            )
            make_avsc_object(convert_to_dict(self.inputs_record_schema), self.names)
        with SourceLine(toolpath_object, "outputs", ValidationException, debug):
            self.outputs_record_schema = cast(
                CWLObjectType,
                make_valid_avro(self.outputs_record_schema, {}, set()),
            )
            make_avsc_object(convert_to_dict(self.outputs_record_schema), self.names)

        self.container_engine = "docker"
        if loadingContext.podman:
            self.container_engine = "podman"
        elif loadingContext.singularity:
            self.container_engine = "singularity"

        if toolpath_object.get("class") is not None and not getdefault(
            loadingContext.disable_js_validation, False
        ):
            validate_js_options: dict[str, list[str] | str | int] | None = None
            if loadingContext.js_hint_options_file is not None:
                try:
                    with open(loadingContext.js_hint_options_file) as options_file:
                        validate_js_options = json.load(options_file)
                except (OSError, ValueError):
                    _logger.error(
                        "Failed to read options file %s",
                        loadingContext.js_hint_options_file,
                    )
                    raise
            if self.doc_schema is not None:
                classname = toolpath_object["class"]
                avroname = classname
                if self.doc_loader and classname in self.doc_loader.vocab:
                    avroname = avro_type_name(self.doc_loader.vocab[classname])
                validate_js_expressions(
                    toolpath_object,
                    self.doc_schema.names[avroname],
                    validate_js_options,
                    self.container_engine,
                    loadingContext.eval_timeout,
                )

        dockerReq, is_req = self.get_requirement("DockerRequirement")

        if (
            dockerReq is not None
            and "dockerOutputDirectory" in dockerReq
            and is_req is not None
            and not is_req
        ):
            _logger.warning(
                SourceLine(item=dockerReq, raise_type=str).makeError(
                    "When 'dockerOutputDirectory' is declared, DockerRequirement "
                    "should go in the 'requirements' section, not 'hints'."
                    ""
                )
            )

        if (
            dockerReq is not None
            and is_req is not None
            and dockerReq.get("dockerOutputDirectory") == "/var/spool/cwl"
        ):
            if is_req:
                # In this specific case, it is legal to have /var/spool/cwl, so skip the check.
                pass
            else:
                # Must be a requirement
                var_spool_cwl_detector(self.tool)
        else:
            var_spool_cwl_detector(self.tool)

    def _init_job(self, joborder: CWLObjectType, runtime_context: RuntimeContext) -> Builder:
        if self.metadata.get("cwlVersion") != INTERNAL_VERSION:
            raise WorkflowException(
                "Process object loaded with version '%s', must update to '%s' in order to execute."
                % (self.metadata.get("cwlVersion"), INTERNAL_VERSION)
            )

        job = copy.deepcopy(joborder)

        make_fs_access = getdefault(runtime_context.make_fs_access, StdFsAccess)
        fs_access = make_fs_access(runtime_context.basedir)

        load_listing_req, _ = self.get_requirement("LoadListingRequirement")

        load_listing = (
            cast(LoadListingType, load_listing_req.get("loadListing"))
            if load_listing_req is not None
            else "no_listing"
        )

        # Validate job order
        try:
            fill_in_defaults(self.tool["inputs"], job, fs_access)

            normalizeFilesDirs(job)
            schema = self.names.get_name("input_record_schema", None)
            if schema is None:
                raise WorkflowException("Missing input record schema: " "{}".format(self.names))
            validate_ex(
                schema,
                job,
                strict=False,
                logger=_logger_validation_warnings,
                vocab=INPUT_OBJ_VOCAB,
            )

            if load_listing != "no_listing":
                get_listing(fs_access, job, recursive=(load_listing == "deep_listing"))

            visit_files(job, functools.partial(add_sizes, fs_access))

            if load_listing == "deep_listing":
                for i, inparm in enumerate(self.tool["inputs"]):
                    k = shortname(inparm["id"])
                    if k not in job:
                        continue
                    v = job[k]
                    dircount = [0]

                    def inc(d: list[int]) -> None:
                        d[0] += 1

                    visit_directories(v, lambda x: inc(dircount))  # noqa: B023
                    if dircount[0] == 0:
                        continue
                    filecount = [0]
                    visit_files(v, lambda x: inc(filecount))  # noqa: B023
                    if filecount[0] > FILE_COUNT_WARNING:
                        # Long lines in this message are okay, will be reflowed based on terminal columns.
                        _logger.warning(
                            strip_dup_lineno(
                                SourceLine(self.tool["inputs"], i, str).makeError(
                                    "Recursive directory listing has resulted "
                                    "in a large number of File objects (%s) passed "
                                    "to the input parameter '%s'.  This may "
                                    "negatively affect workflow performance and memory use.\n\n"
                                    "If this is a problem, use the hint 'cwltool:LoadListingRequirement' "
                                    'with "shallow_listing" or "no_listing" to change the directory '
                                    """listing behavior:

$namespaces:
  cwltool: "http://commonwl.org/cwltool#"
hints:
  cwltool:LoadListingRequirement:
    loadListing: shallow_listing

""" % (filecount[0], k)
                                )
                            )
                        )

        except (ValidationException, WorkflowException) as err:
            raise WorkflowException("Invalid job input record:\n" + str(err)) from err

        files: MutableSequence[CWLFileType | CWLDirectoryType] = []
        bindings = CommentedSeq()
        outdir = ""
        tmpdir = ""
        stagedir = ""

        docker_req, docker_required = self.get_requirement("DockerRequirement")
        default_docker = None
        mpi_req, mpi_required = self.get_requirement(MPIRequirementName)

        if docker_req is None and runtime_context.default_container:
            default_docker = runtime_context.default_container

        if (
            docker_req is not None
            and runtime_context.use_container
            and not runtime_context.singularity
            and not runtime_context.user_space_docker_cmd
            and mpi_req is not None
        ):
            if mpi_required:
                if docker_required:
                    raise UnsupportedRequirement(
                        "No support for DockerRequirement and MPIRequirement "
                        "both being required, unless Singularity or uDocker is being used."
                    )
                else:
                    _logger.warning(
                        "MPI has been required while DockerRequirement is hinted "
                        "and neither Singularity nor uDocker is being used, discarding Docker hint(s)."
                    )
                    self.hints = [h for h in self.hints if h["class"] != "DockerRequirement"]
                    docker_req = None
                    docker_required = False
            else:
                if docker_required:
                    _logger.warning(
                        "Docker has been required (and neither Singularity nor "
                        "uDocker is being used) while MPI is hinted, discarding MPI hint(s)/"
                    )
                    self.hints = [h for h in self.hints if h["class"] != MPIRequirementName]
                else:
                    raise UnsupportedRequirement(
                        "Both Docker and MPI have been hinted and neither "
                        "Singularity nor uDocker are being used - don't know what to do."
                    )

        if (docker_req or default_docker) and runtime_context.use_container:
            if docker_req is not None:
                # Check if docker output directory is absolute
                if docker_req.get("dockerOutputDirectory") and cast(
                    str, docker_req.get("dockerOutputDirectory")
                ).startswith("/"):
                    outdir = cast(str, docker_req.get("dockerOutputDirectory"))
                else:
                    outdir = cast(
                        str,
                        docker_req.get("dockerOutputDirectory")
                        or runtime_context.docker_outdir
                        or random_outdir(),
                    )
            elif default_docker is not None:
                outdir = runtime_context.docker_outdir or random_outdir()
            tmpdir = runtime_context.docker_tmpdir or "/tmp"  # nosec
            stagedir = runtime_context.docker_stagedir or "/var/lib/cwl"
        else:
            if self.tool["class"] == "CommandLineTool":
                outdir = fs_access.realpath(runtime_context.get_outdir())
                tmpdir = fs_access.realpath(runtime_context.get_tmpdir())
                stagedir = fs_access.realpath(runtime_context.get_stagedir())

        cwl_version = cast(
            str,
            self.metadata.get(ORIGINAL_CWLVERSION, None),
        )
        builder = Builder(
            job,
            files,
            bindings,
            self.schemaDefs,
            self.names,
            self.requirements,
            self.hints,
            {},
            runtime_context.mutation_manager,
            self.formatgraph,
            make_fs_access,
            fs_access,
            runtime_context.job_script_provider,
            runtime_context.eval_timeout,
            runtime_context.debug,
            runtime_context.js_console,
            runtime_context.force_docker_pull,
            load_listing,
            outdir,
            tmpdir,
            stagedir,
            cwl_version,
            self.container_engine,
        )

        bindings.extend(
            builder.bind_input(
                self.inputs_record_schema,
                job,
                discover_secondaryFiles=getdefault(runtime_context.toplevel, False),
            )
        )

        if self.tool.get("baseCommand"):
            for index, command in enumerate(aslist(self.tool["baseCommand"])):
                bindings.append({"position": [-1000000, index], "datum": command})

        if self.tool.get("arguments"):
            for i, arg in enumerate(self.tool["arguments"]):
                lc = self.tool["arguments"].lc.data[i]
                filename = self.tool["arguments"].lc.filename
                bindings.lc.add_kv_line_col(len(bindings), lc)
                if isinstance(arg, MutableMapping):
                    arg = copy.deepcopy(arg)
                    if arg.get("position"):
                        position = arg.get("position")
                        if isinstance(position, str):  # no need to test the
                            # CWLVersion as the v1.0
                            # schema only allows ints
                            position = builder.do_eval(position)
                            if position is None:
                                position = 0
                        arg["position"] = [position, i]
                    else:
                        arg["position"] = [0, i]
                    bindings.append(arg)
                elif ("$(" in arg) or ("${" in arg):
                    cm = CommentedMap((("position", [0, i]), ("valueFrom", arg)))
                    cm.lc.add_kv_line_col("valueFrom", lc)
                    cm.lc.filename = filename
                    bindings.append(cm)
                else:
                    cm = CommentedMap((("position", [0, i]), ("datum", arg)))
                    cm.lc.add_kv_line_col("datum", lc)
                    cm.lc.filename = filename
                    bindings.append(cm)

        # use python2 like sorting of heterogeneous lists
        # (containing str and int types),
        key = functools.cmp_to_key(cmp_like_py2)

        # This awkward construction replaces the contents of
        # "bindings" in place (because Builder expects it to be
        # mutated in place, sigh, I'm sorry) with its contents sorted,
        # supporting different versions of Python and ruamel.yaml with
        # different behaviors/bugs in CommentedSeq.
        bindings_copy = copy.deepcopy(bindings)
        del bindings[:]
        bindings.extend(sorted(bindings_copy, key=key))

        if self.tool["class"] != "Workflow":
            builder.resources = self.evalResources(builder, runtime_context)
        return builder

    def evalResources(
        self, builder: Builder, runtimeContext: RuntimeContext
    ) -> dict[str, int | float]:
        resourceReq, _ = self.get_requirement("ResourceRequirement")
        if resourceReq is None:
            resourceReq = {}

        cwl_version = self.metadata.get(ORIGINAL_CWLVERSION, None)
        if cwl_version == "v1.0":
            ram = 1024
        else:
            ram = 256
        request: dict[str, int | float | str] = {
            "coresMin": 1,
            "coresMax": 1,
            "ramMin": ram,
            "ramMax": ram,
            "tmpdirMin": 1024,
            "tmpdirMax": 1024,
            "outdirMin": 1024,
            "outdirMax": 1024,
        }

        cudaReq, _ = self.get_requirement("http://commonwl.org/cwltool#CUDARequirement")
        if cudaReq:
            request["cudaDeviceCountMin"] = 1
            request["cudaDeviceCountMax"] = 1

        for rsc, a in (
            (resourceReq, "cores"),
            (resourceReq, "ram"),
            (resourceReq, "tmpdir"),
            (resourceReq, "outdir"),
            (cudaReq, "cudaDeviceCount"),
        ):
            if rsc is None:
                continue
            mn: int | float | None = None
            mx: int | float | None = None
            if rsc.get(a + "Min"):
                with SourceLine(rsc, f"{a}Min", WorkflowException, runtimeContext.debug):
                    mn = cast(
                        Union[int, float],
                        eval_resource(builder, cast(Union[str, int, float], rsc[a + "Min"])),
                    )
            if rsc.get(a + "Max"):
                with SourceLine(rsc, f"{a}Max", WorkflowException, runtimeContext.debug):
                    mx = cast(
                        Union[int, float],
                        eval_resource(builder, cast(Union[str, int, float], rsc[a + "Max"])),
                    )
            if mn is None:
                mn = mx
            elif mx is None:
                mx = mn

            if mn is not None:
                request[a + "Min"] = mn
                request[a + "Max"] = cast(Union[int, float], mx)

        request_evaluated = cast(dict[str, Union[int, float]], request)
        if runtimeContext.select_resources is not None:
            # Call select resources hook
            return runtimeContext.select_resources(request_evaluated, runtimeContext)

        defaultReq = {
            "cores": request_evaluated["coresMin"],
            "ram": math.ceil(request_evaluated["ramMin"]),
            "tmpdirSize": math.ceil(request_evaluated["tmpdirMin"]),
            "outdirSize": math.ceil(request_evaluated["outdirMin"]),
        }
        if cudaReq:
            defaultReq["cudaDeviceCount"] = request_evaluated["cudaDeviceCountMin"]
        return defaultReq

    def checkRequirements(
        self,
        rec: MutableSequence[CWLObjectType] | CWLObjectType | CWLOutputType | None,
        supported_process_requirements: Iterable[str],
    ) -> None:
        """Check the presence of unsupported requirements."""
        if isinstance(rec, MutableMapping):
            if "requirements" in rec:
                debug = _logger.isEnabledFor(logging.DEBUG)
                for i, entry in enumerate(
                    cast(MutableSequence[CWLObjectType], rec["requirements"])
                ):
                    with SourceLine(rec["requirements"], i, UnsupportedRequirement, debug):
                        if cast(str, entry["class"]) not in supported_process_requirements:
                            raise UnsupportedRequirement(
                                f"Unsupported requirement {entry['class']}."
                            )

    def validate_hints(self, avsc_names: Names, hints: list[CWLObjectType], strict: bool) -> None:
        """Process the hints field."""
        if self.doc_loader is None:
            return
        debug = _logger.isEnabledFor(logging.DEBUG)
        for i, r in enumerate(hints):
            sl = SourceLine(hints, i, ValidationException, debug)
            with sl:
                classname = cast(str, r["class"])
                avroname = classname
                if classname in self.doc_loader.vocab:
                    avroname = avro_type_name(self.doc_loader.vocab[classname])
                if avsc_names.get_name(avroname, None) is not None:
                    plain_hint = {
                        key: r[key] for key in r if key not in self.doc_loader.identifiers
                    }  # strip identifiers
                    validate_ex(
                        cast(
                            Schema,
                            avsc_names.get_name(avroname, None),
                        ),
                        plain_hint,
                        strict=strict,
                        vocab=self.doc_loader.vocab,
                    )
                elif r["class"] in ("NetworkAccess", "LoadListingRequirement"):
                    pass
                else:
                    _logger.info(str(sl.makeError("Unknown hint %s" % (r["class"]))))

    def visit(self, op: Callable[[CommentedMap], None]) -> None:
        op(self.tool)

    @abc.abstractmethod
    def job(
        self,
        job_order: CWLObjectType,
        output_callbacks: OutputCallbackType,
        runtimeContext: RuntimeContext,
    ) -> JobsGeneratorType:
        pass

    def __str__(self) -> str:
        """Return the id of this CWL process."""
        return f"{type(self).__name__}: {self.tool['id']}"


_names: set[str] = set()


def uniquename(stem: str, names: set[str] | None = None) -> str:
    """Construct a thread-unique name using the given stem as a prefix."""
    if names is None:
        names = _names
    c = 1
    u = stem
    while u in names:
        c += 1
        u = f"{stem}_{c}"
    names.add(u)
    return u


def nestdir(base: str, deps: CWLFileType | CWLDirectoryType) -> CWLFileType | CWLDirectoryType:
    """Add intermediate directory objects to preserve the relative layout."""
    dirname = os.path.dirname(base) + "/"
    subid = deps["location"]
    if subid.startswith(dirname):
        s2 = subid[len(dirname) :]
        sp = s2.split("/")
        sp.pop()
        while sp:
            loc = dirname + "/".join(sp)
            nx = sp.pop()
            deps = CWLDirectoryType(
                **{
                    "class": "Directory",
                    "basename": nx,
                    "listing": [deps],
                    "location": loc,
                }
            )
    return deps


def mergedirs(
    listing: MutableSequence[CWLFileType | CWLDirectoryType],
) -> MutableSequence[CWLFileType | CWLDirectoryType]:
    r: list[CWLFileType | CWLDirectoryType] = []
    ents: dict[str, CWLFileType | CWLDirectoryType] = {}
    for e in listing:
        basename = e["basename"]
        if basename not in ents:
            ents[basename] = e
        elif e["location"] != ents[basename]["location"]:
            raise ValidationException(
                "Conflicting basename in listing or secondaryFiles, '%s' used by both '%s' and '%s'"
                % (basename, e["location"], ents[basename]["location"])
            )
        elif is_directory(e) and "listing" in e:
            # name already in entries
            # merge it into the existing listing
            cast(CWLDirectoryType, ents[basename]).setdefault("listing", []).extend(e["listing"])
    for e in ents.values():
        if is_directory(e) and "listing" in e:
            e["listing"] = mergedirs(e["listing"])
    r.extend(ents.values())
    return r


CWL_IANA = "https://www.iana.org/assignments/media-types/application/cwl"


def scandeps(
    base: str,
    doc: (
        CWLFileType
        | CWLDirectoryType
        | CWLObjectType
        | Sequence[CWLFileType | CWLDirectoryType | CWLObjectType]
    ),
    reffields: set[str],
    urlfields: set[str],
    loadref: Callable[[str, str], CommentedMap | CommentedSeq | str | None],
    urljoin: Callable[[str, str], str] = urllib.parse.urljoin,
    nestdirs: bool = True,
) -> MutableSequence[CWLFileType | CWLDirectoryType]:
    """
    Search for external files references in a CWL document or input object.

    Looks for objects with 'class: File' or 'class: Directory' and
    adds them to the list of dependencies.

    :param base: the base URL for relative references.
    :param doc: a CWL document or input object
    :param urlfields: added as a File dependency
    :param reffields: field name like a workflow step 'run'; will be
      added as a dependency and also loaded (using the 'loadref'
      function) and recursively scanned for dependencies.  Those
      dependencies will be added as secondary files to the primary file.
    :param nestdirs: if true, create intermediate directory objects when
      a file is located in a subdirectory under the starting directory.
      This is so that if the dependencies are materialized, they will
      produce the same relative file system locations.
    :returns: A list of File or Directory dependencies
    """
    r: MutableSequence[CWLFileType | CWLDirectoryType] = []
    if isinstance(doc, MutableMapping):
        if "id" in doc:
            if cast(str, doc["id"]).startswith("file://"):
                df, _ = urllib.parse.urldefrag(cast(str, doc["id"]))
                if base != df:
                    r.append(CWLFileType(**{"class": "File", "location": df, "format": CWL_IANA}))
                    base = df

        if is_file_or_directory(doc) and "location" in urlfields:
            u = doc.get("location", doc.get("path"))
            if u and not u.startswith("_:"):
                deps: CWLFileType | CWLDirectoryType
                if is_file(doc):
                    deps = CWLFileType(
                        **{
                            "class": "File",
                        }
                    )
                    if "secondaryFiles" in doc:
                        deps["secondaryFiles"] = scandeps(
                            base,
                            doc["secondaryFiles"],
                            reffields,
                            urlfields,
                            loadref,
                            urljoin=urljoin,
                            nestdirs=nestdirs,
                        )
                else:
                    deps = CWLDirectoryType(
                        **{
                            "class": "Directory",
                        }
                    )
                    if "listing" in doc:
                        deps["listing"] = doc["listing"]
                deps["location"] = urljoin(base, u)
                if "basename" in doc:
                    deps["basename"] = doc["basename"]
                if nestdirs:
                    deps = nestdir(base, deps)
                r.append(deps)
            else:
                if is_directory(doc) and "listing" in doc:
                    r.extend(
                        scandeps(
                            base,
                            doc["listing"],
                            reffields,
                            urlfields,
                            loadref,
                            urljoin=urljoin,
                            nestdirs=nestdirs,
                        )
                    )
                elif is_file(doc) and "secondaryFiles" in doc:
                    r.extend(
                        scandeps(
                            base,
                            doc["secondaryFiles"],
                            reffields,
                            urlfields,
                            loadref,
                            urljoin=urljoin,
                            nestdirs=nestdirs,
                        )
                    )

        for k, v in doc.items():
            if k in reffields:
                for u2 in aslist(v):
                    if isinstance(u2, MutableMapping):
                        r.extend(
                            scandeps(
                                base,
                                u2,
                                reffields,
                                urlfields,
                                loadref,
                                urljoin=urljoin,
                                nestdirs=nestdirs,
                            )
                        )
                    else:
                        subid = urljoin(base, u2)
                        basedf, _ = urllib.parse.urldefrag(base)
                        subiddf, _ = urllib.parse.urldefrag(subid)
                        if basedf == subiddf:
                            continue
                        sub = cast(
                            Union[MutableSequence[CWLObjectType], CWLObjectType],
                            loadref(base, u2),
                        )
                        deps2 = CWLFileType(
                            **{
                                "class": "File",
                                "location": subid,
                                "format": CWL_IANA,
                            }
                        )
                        sf = scandeps(
                            subid,
                            sub,
                            reffields,
                            urlfields,
                            loadref,
                            urljoin=urljoin,
                            nestdirs=nestdirs,
                        )
                        if sf:
                            deps2["secondaryFiles"] = mergedirs(sf)
                        if nestdirs:
                            r.append(nestdir(base, deps2))
                        else:
                            r.append(deps2)
            elif k in urlfields and k != "location":
                for u3 in aslist(v):
                    deps = CWLFileType(**{"class": "File", "location": urljoin(base, u3)})
                    if nestdirs:
                        deps = nestdir(base, deps)
                    r.append(deps)
            elif is_file_or_directory(doc) and k in (
                "listing",
                "secondaryFiles",
            ):
                # should be handled earlier.
                pass
            else:
                r.extend(
                    scandeps(
                        base,
                        cast(Union[MutableSequence[CWLObjectType], CWLObjectType], v),
                        reffields,
                        urlfields,
                        loadref,
                        urljoin=urljoin,
                        nestdirs=nestdirs,
                    )
                )
    elif isinstance(doc, MutableSequence):
        for d in doc:
            r.extend(
                scandeps(
                    base,
                    d,
                    reffields,
                    urlfields,
                    loadref,
                    urljoin=urljoin,
                    nestdirs=nestdirs,
                )
            )

    if r:
        normalizeFilesDirs(r)

    return r


def compute_checksums(fs_access: StdFsAccess, fileobj: CWLFileType) -> None:
    """Compute a SHA1 checksum for the given file and store it as an attribute."""
    if "checksum" not in fileobj:
        checksum = hashlib.sha1()  # nosec
        location = fileobj["location"]
        if "contents" in fileobj:
            contents = fileobj["contents"].encode("utf-8")
            checksum.update(contents)
            fileobj["size"] = len(contents)
        else:
            with fs_access.open(location, "rb") as f:
                contents = f.read(1024 * 1024)
                while contents != b"":
                    checksum.update(contents)
                    contents = f.read(1024 * 1024)
            fileobj["size"] = fs_access.size(location)
        fileobj["checksum"] = "sha1$%s" % checksum.hexdigest()
